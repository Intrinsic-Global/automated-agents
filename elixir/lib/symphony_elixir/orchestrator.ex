defmodule SymphonyElixir.Orchestrator do
  @moduledoc """
  Polls the configured issue tracker and dispatches repository copies to Codex-backed workers.
  """

  use GenServer
  require Logger
  import Bitwise, only: [<<<: 2]

  alias SymphonyElixir.{AgentRunner, Config, Eligibility, StatusDashboard, Tracker, Workspace}
  alias SymphonyElixir.Coordination.{AgentResult, Budget, Candidate, Coordinator, Policy, Store}
  alias SymphonyElixir.Linear.Client, as: LinearClient
  alias SymphonyElixir.Tracker.Issue

  @continuation_retry_delay_ms 1_000
  @failure_retry_base_ms 10_000
  # Slightly above the dashboard render interval so "checking now…" can render.
  @poll_transition_render_delay_ms 20
  @empty_codex_totals %{
    input_tokens: 0,
    output_tokens: 0,
    total_tokens: 0,
    seconds_running: 0
  }

  defmodule State do
    @moduledoc """
    Runtime state for the orchestrator polling loop.
    """

    defstruct [
      :poll_interval_ms,
      :max_concurrent_agents,
      :next_poll_due_at_ms,
      :poll_check_in_progress,
      :tick_timer_ref,
      :tick_token,
      :agent_runner,
      :runner_opts,
      task_supervisor: SymphonyElixir.TaskSupervisor,
      running: %{},
      completed: MapSet.new(),
      claimed: MapSet.new(),
      blocked: %{},
      retry_attempts: %{},
      continuation_attempts: %{},
      coordination_pending: %{},
      codex_totals: nil,
      codex_rate_limits: nil
    ]
  end

  @doc false
  @spec start_link(keyword()) :: GenServer.on_start()
  def start_link(opts \\ []) do
    name = Keyword.get(opts, :name, __MODULE__)
    GenServer.start_link(__MODULE__, opts, name: name)
  end

  @impl true
  def init(opts) do
    case Config.settings() do
      {:ok, config} ->
        now_ms = System.monotonic_time(:millisecond)

        state = %State{
          poll_interval_ms: config.polling.interval_ms,
          max_concurrent_agents: config.agent.max_concurrent_agents,
          next_poll_due_at_ms: now_ms,
          poll_check_in_progress: false,
          tick_timer_ref: nil,
          tick_token: nil,
          task_supervisor: Keyword.get(opts, :task_supervisor, SymphonyElixir.TaskSupervisor),
          agent_runner: Keyword.get(opts, :agent_runner, AgentRunner),
          runner_opts: Keyword.get(opts, :runner_opts, []),
          codex_totals: @empty_codex_totals,
          codex_rate_limits: nil
        }

        run_terminal_workspace_cleanup()
        state = schedule_tick(state, 0)

        {:ok, state}

      {:error, reason} ->
        {:stop, reason}
    end
  end

  @impl true
  def handle_info({:tick, tick_token}, %{tick_token: tick_token} = state)
      when is_reference(tick_token) do
    state = refresh_runtime_config(state)

    state = %{
      state
      | poll_check_in_progress: true,
        next_poll_due_at_ms: nil,
        tick_timer_ref: nil,
        tick_token: nil
    }

    notify_dashboard()
    :ok = schedule_poll_cycle_start()
    {:noreply, state}
  end

  def handle_info({:tick, _tick_token}, state), do: {:noreply, state}

  def handle_info(:tick, state) do
    state = refresh_runtime_config(state)

    state = %{
      state
      | poll_check_in_progress: true,
        next_poll_due_at_ms: nil,
        tick_timer_ref: nil,
        tick_token: nil
    }

    notify_dashboard()
    :ok = schedule_poll_cycle_start()
    {:noreply, state}
  end

  def handle_info(:run_poll_cycle, state) do
    state = refresh_runtime_config(state)
    state = maybe_dispatch(state)
    state = schedule_tick(state, state.poll_interval_ms)
    state = %{state | poll_check_in_progress: false}

    notify_dashboard()
    {:noreply, state}
  end

  def handle_info(
        {:DOWN, ref, :process, _pid, reason},
        %{running: running} = state
      ) do
    case find_issue_id_for_ref(running, ref) do
      nil ->
        {:noreply, state}

      issue_id ->
        {running_entry, state} = pop_running_entry(state, issue_id)
        {:noreply, handle_worker_down(state, issue_id, running_entry, reason)}
    end
  end

  def handle_info({:coordination_finished, issue_id, execution_id, result}, state) do
    case Map.get(state.coordination_pending, issue_id) do
      %{execution_id: ^execution_id, entry: entry, worker_reason: worker_reason, timer_ref: timer_ref} ->
        Process.cancel_timer(timer_ref)
        state = %{state | coordination_pending: Map.delete(state.coordination_pending, issue_id)}
        state = release_specialist_hold(state, issue_id, entry)
        state = apply_coordination_result(state, issue_id, execution_id, entry, worker_reason, result)
        notify_dashboard()
        {:noreply, state}

      _ ->
        {:noreply, state}
    end
  end

  def handle_info({:coordination_timeout, issue_id, execution_id}, state) do
    case Map.get(state.coordination_pending, issue_id) do
      %{execution_id: ^execution_id, entry: entry, worker_reason: worker_reason} ->
        state = %{state | coordination_pending: Map.delete(state.coordination_pending, issue_id)}

        state =
          apply_coordination_result(
            state,
            issue_id,
            execution_id,
            entry,
            worker_reason,
            {:error, :planner_timeout}
          )

        notify_dashboard()
        {:noreply, state}

      _ ->
        {:noreply, state}
    end
  end

  def handle_info({:worker_runtime_info, issue_id, runtime_info}, %{running: running} = state)
      when is_binary(issue_id) and is_map(runtime_info) do
    case Map.get(running, issue_id) do
      nil ->
        {:noreply, state}

      running_entry ->
        updated_running_entry =
          running_entry
          |> maybe_put_runtime_value(:worker_host, runtime_info[:worker_host])
          |> maybe_put_runtime_value(:workspace_path, runtime_info[:workspace_path])

        notify_dashboard()
        {:noreply, %{state | running: Map.put(running, issue_id, updated_running_entry)}}
    end
  end

  def handle_info(
        {:codex_worker_update, issue_id, %{event: _, timestamp: _} = update},
        %{running: running} = state
      ) do
    case Map.get(running, issue_id) do
      nil ->
        {:noreply, state}

      running_entry ->
        {updated_running_entry, token_delta} = integrate_codex_update(running_entry, update)

        state =
          state
          |> apply_codex_token_delta(token_delta)
          |> apply_codex_rate_limits(update)

        notify_dashboard()
        {:noreply, %{state | running: Map.put(running, issue_id, updated_running_entry)}}
    end
  end

  def handle_info({:codex_worker_update, _issue_id, _update}, state), do: {:noreply, state}

  def handle_info({:retry_issue, issue_id, retry_token}, state) do
    result =
      case pop_retry_attempt_state(state, issue_id, retry_token) do
        {:ok, attempt, metadata, state} -> handle_retry_issue(state, issue_id, attempt, metadata)
        :missing -> {:noreply, state}
      end

    notify_dashboard()
    result
  end

  def handle_info({:retry_issue, _issue_id}, state), do: {:noreply, state}

  def handle_info(msg, state) do
    Logger.debug("Orchestrator ignored message: #{inspect(msg)}")
    {:noreply, state}
  end

  defp handle_agent_down(:normal, state, issue_id, running_entry, session_id) do
    handle_normal_agent_down(state, issue_id, running_entry, session_id)
  end

  defp handle_normal_agent_down(state, issue_id, running_entry, session_id) do
    if input_required_blocker?(running_entry) do
      block_input_required_agent_down(state, issue_id, running_entry, session_id, :normal)
    else
      schedule_normal_continuation(state, issue_id, running_entry, session_id)
    end
  end

  defp maybe_start_coordination(state, reason, issue_id, running_entry, session_id) do
    settings = Config.settings!().coordination

    cond do
      not settings.enabled ->
        :continue

      match?({:workspace_hook_skipped, _}, reason) ->
        :continue

      input_required_blocker?(running_entry) ->
        :continue

      true ->
        start_coordination_evaluation(state, issue_id, running_entry, session_id, reason)
    end
  end

  defp handle_worker_down(state, issue_id, running_entry, reason) do
    state = record_session_completion_totals(state, running_entry)
    session_id = running_entry_session_id(running_entry)

    state =
      case persist_worker_agent_result(running_entry, reason) do
        {:error, error} ->
          block_issue_from_entry(state, issue_id, running_entry, error)

        :ok ->
          apply_worker_down_coordination(state, issue_id, running_entry, reason, session_id)
      end

    Logger.info("Agent task finished for issue_id=#{issue_id} session_id=#{session_id} reason=#{inspect(reason)}")
    notify_dashboard()
    state
  end

  defp apply_worker_down_coordination(
         state,
         issue_id,
         %{coordination_incoming_delegation: true} = entry,
         :normal,
         _session_id
       ) do
    hold_completed_delegation(state, issue_id, entry)
  end

  defp apply_worker_down_coordination(
         state,
         issue_id,
         %{coordination_incoming_delegation: true} = entry,
         reason,
         _session_id
       ) do
    block_issue_from_entry(state, issue_id, entry, "delegated task failed: #{inspect(reason)}")
  end

  defp apply_worker_down_coordination(state, issue_id, running_entry, reason, session_id) do
    apply_worker_down_coordination_normal(state, issue_id, running_entry, reason, session_id)
  end

  defp apply_worker_down_coordination_normal(state, issue_id, running_entry, reason, session_id) do
    case maybe_start_coordination(state, reason, issue_id, running_entry, session_id) do
      {:started, updated_state} ->
        updated_state

      :continue when reason == :normal ->
        handle_agent_down(reason, state, issue_id, running_entry, session_id)

      :continue ->
        handle_abnormal_agent_down(reason, state, issue_id, running_entry, session_id)

      {:error, error} ->
        block_issue_from_entry(state, issue_id, running_entry, error)
    end
  end

  defp start_coordination_evaluation(state, issue_id, entry, session_id, worker_reason) do
    settings = Config.settings!().coordination

    with true <- map_size(state.coordination_pending) < settings.max_concurrent_decisions,
         {:ok, actions} <- Store.list_actions(settings.state_root, issue_id),
         {:ok, results} <- Store.list_agent_results(settings.state_root, issue_id),
         true <- length(actions) < settings.max_decisions_per_assignment,
         {:ok, allowed_actions} <-
           Budget.allowed_actions(results, actions, %{
             enabled_actions: coordination_enabled_actions(settings),
             max_agent_executions: settings.max_agent_executions,
             max_delegation_depth: settings.max_delegation_depth,
             max_total_tokens_per_assignment: settings.max_total_tokens_per_assignment,
             max_consecutive_no_progress: settings.max_consecutive_no_progress,
             max_review_cycles: settings.max_review_cycles,
             max_active_age_ms: settings.max_active_age_ms
           }),
         allowed_actions = Policy.restrict_completion_action(allowed_actions, entry.issue, []),
         true <- allowed_actions != [],
         {:ok, execution, candidate_evidence} <- coordination_execution(entry, worker_reason),
         allowed_actions =
           restrict_failed_execution_actions(allowed_actions, candidate_evidence, worker_reason, entry),
         true <- allowed_actions != [] do
      execution_id = entry.execution_id
      parent = self()
      assignment = coordination_assignment(entry.issue, allowed_actions, settings)
      evidence = candidate_evidence_record(candidate_evidence) ++ prior_execution_evidence(results, execution_id)

      opts = [
        request_id: execution_id,
        enabled_actions: allowed_actions,
        enabled_roles: ["coding", "reviewer"],
        active_states: Config.settings!().tracker.active_states,
        required_labels: Config.settings!().tracker.required_labels,
        review_states: settings.review_states,
        review_required_labels: Enum.uniq(Config.settings!().tracker.required_labels ++ settings.review_required_labels),
        issue_fetcher: coordination_issue_fetcher(state)
      ]

      opts = maybe_add_coordination_planner(opts, state)

      identity = %{parent: parent, issue_id: issue_id, execution_id: execution_id}
      evaluation = {assignment, entry.issue, execution, evidence, opts}

      case start_coordination_task(state.task_supervisor, identity, evaluation) do
        {:ok, _pid} ->
          timeout = settings_timeout()
          timer_ref = Process.send_after(self(), {:coordination_timeout, issue_id, execution_id}, timeout)

          pending =
            Map.put(state.coordination_pending, issue_id, %{
              execution_id: execution_id,
              entry: entry,
              worker_reason: worker_reason,
              timer_ref: timer_ref
            })

          Logger.info("Started coordination evaluation issue_id=#{issue_id} execution_id=#{execution_id} session_id=#{session_id}")
          {:started, %{state | coordination_pending: pending}}

        {:error, reason} ->
          {:error, "unable to start coordination planner: #{inspect(reason)}"}
      end
    else
      false -> {:error, "coordination decision, concurrency, or action budget exhausted"}
      {:error, :no_progress_budget_exhausted} -> {:error, "coordination no-progress budget exhausted"}
      {:error, :active_age_budget_exhausted} -> {:error, "coordination active-age budget exhausted"}
      {:error, reason} -> {:error, "coordination preflight failed: #{inspect(reason)}"}
    end
  end

  defp coordination_enabled_actions(settings) do
    actions = ["continue", "request_review", "block", "complete"]

    if settings.allow_coding_delegation or settings.delegation_targets != [],
      do: ["delegate", "reconcile" | actions],
      else: actions
  end

  defp coordination_execution(entry, :normal) do
    if is_binary(Map.get(entry, :coordination_message_id)) do
      case Map.get(entry, :agent_result) do
        %{"status" => "valid", "result" => %{"candidate" => nil} = result} ->
          {:ok, completed_execution(entry, result), nil}

        _ ->
          {:error, :specialist_result_missing_or_invalid}
      end
    else
      coordination_candidate_execution(entry)
    end
  end

  defp coordination_execution(entry, _worker_reason) do
    case Map.get(entry, :agent_result) do
      %{"status" => "valid", "result" => %{"candidate" => %{} = candidate} = result} ->
        case Candidate.verify(candidate, Map.get(entry, :workspace_path) || "") do
          {:ok, evidence} -> {:ok, completed_execution(entry, result), evidence}
          {:error, _reason} -> {:ok, failed_execution(entry), nil}
        end

      _ ->
        {:ok, failed_execution(entry), nil}
    end
  end

  defp coordination_candidate_execution(entry) do
    with %{"status" => "valid", "result" => %{"candidate" => %{} = candidate} = result} <-
           Map.get(entry, :agent_result),
         {:ok, evidence} <- Candidate.verify(candidate, Map.get(entry, :workspace_path) || "") do
      {:ok, completed_execution(entry, result), evidence}
    else
      {:error, reason} -> {:error, reason}
      _ -> {:error, :candidate_missing_or_invalid}
    end
  end

  defp completed_execution(entry, result) do
    %{
      "execution_id" => entry.execution_id,
      "agent_role" => result["agent_role"],
      "status" => "completed",
      "outcome" => result["outcome"],
      "summary" => result["summary"],
      "findings" => result["findings"],
      "requests" => result["requests"]
    }
  end

  defp failed_execution(entry) do
    %{
      "execution_id" => entry.execution_id,
      "agent_role" => Config.settings!().coordination.role,
      "status" => "failed",
      "outcome" => "worker_failed",
      "summary" => "Worker exited abnormally. Inspect the local run logs for details."
    }
  end

  defp candidate_evidence_record(nil), do: []

  defp candidate_evidence_record(candidate_evidence) do
    [
      %{
        "ref" => "candidate:" <> candidate_evidence["commit"],
        "kind" => "candidate",
        "status" => "independently_reproduced",
        "summary" => "Host verified clean workspace commit, tree, and base ancestry.",
        "digest" => :crypto.hash(:sha256, candidate_evidence["tree"]) |> Base.encode16(case: :lower)
      }
    ]
  end

  defp restrict_failed_execution_actions(actions, nil, :normal, %{coordination_message_id: message_id})
       when is_binary(message_id),
       do: Enum.filter(actions, &(&1 in ["continue", "delegate", "block"]))

  defp restrict_failed_execution_actions(actions, nil, :normal, _entry), do: actions

  defp restrict_failed_execution_actions(actions, nil, _worker_reason, _entry),
    do: Enum.filter(actions, &(&1 in ["continue", "block"]))

  defp restrict_failed_execution_actions(actions, _candidate_evidence, _worker_reason, _entry), do: actions

  defp start_coordination_task(supervisor, identity, evaluation) do
    Task.Supervisor.start_child(supervisor, fn ->
      result = safely_evaluate_coordination(evaluation)
      send(identity.parent, {:coordination_finished, identity.issue_id, identity.execution_id, result})
    end)
  end

  defp safely_evaluate_coordination({assignment, issue, execution, evidence, opts}) do
    Coordinator.evaluate(assignment, issue, execution, evidence, opts)
  rescue
    error -> {:error, {:coordinator_failure, error.__struct__}}
  catch
    kind, reason -> {:error, {:coordinator_failure, kind, reason}}
  end

  defp settings_timeout do
    settings = Config.settings!()
    min(settings.coordination.max_active_age_ms, settings.codex.turn_timeout_ms + 5_000)
  end

  defp coordination_assignment(%Issue{} = issue, allowed_actions, settings) do
    targets =
      cond do
        settings.delegation_targets != [] -> settings.delegation_targets
        settings.allow_coding_delegation -> [settings.role]
        true -> []
      end

    %{
      "assignment_id" => issue.id,
      "policy_version" => "coordination-policy-v1",
      "allowed_actions" => allowed_actions,
      "allowed_roles" => ["coding", "reviewer"],
      "allowed_targets" => targets,
      "allowed_scope" => [issue.identifier]
    }
  end

  defp fetch_coordination_issue(issue_id) do
    case Tracker.fetch_issues_by_ids([issue_id]) do
      {:ok, issues} ->
        case find_issue_by_id(issues, issue_id) do
          %Issue{} = issue -> {:ok, issue}
          nil -> {:error, :issue_missing}
        end

      {:error, reason} ->
        {:error, reason}
    end
  end

  defp prior_execution_evidence(results, current_execution_id) do
    results
    |> Enum.reject(&(&1["execution_id"] == current_execution_id))
    |> Enum.take(5)
    |> Enum.flat_map(fn result_record ->
      execution_id = result_record["execution_id"]
      digest = result_record["payload_digest"]
      result = result_record["result"]

      if valid_prior_execution_evidence?(execution_id, digest, result) do
        outcome = get_in(result, ["result", "outcome"]) || "unknown"
        role = get_in(result, ["result", "agent_role"])
        candidate_tree = prior_candidate_tree(result, role)

        report = prior_agent_findings(result, role)

        [
          %{
            "ref" => "execution:" <> execution_id,
            "kind" => "execution",
            "status" => result["status"],
            "summary" => "Prior run outcome=#{outcome}; candidate tree=#{candidate_tree}. #{report}",
            "digest" => digest
          }
        ]
      else
        []
      end
    end)
  end

  defp prior_candidate_tree(result, role) when role in ["coding", "reviewer"],
    do: get_in(result, ["candidate_evidence", "tree"]) || "missing"

  defp prior_candidate_tree(_result, _role), do: "not applicable (specialist report)"

  defp prior_agent_findings(result, role) when is_binary(role) and role not in ["coding", "reviewer"] do
    case get_in(result, ["result", "findings"]) do
      findings when is_list(findings) and findings != [] ->
        rendered =
          findings
          |> Enum.take(5)
          |> Enum.map_join("; ", fn finding ->
            "#{finding["id"]} (#{finding["severity"]}): #{finding["summary"]}"
          end)

        "Specialist report (agent claim, not independent verification): #{String.slice(rendered, 0, 1_200)}"

      _ ->
        "Specialist report contains no structured findings."
    end
  end

  defp prior_agent_findings(_result, _role), do: ""

  defp valid_prior_execution_evidence?(execution_id, digest, result) do
    is_binary(execution_id) and String.valid?(execution_id) and String.trim(execution_id) != "" and
      byte_size(execution_id) <= 128 and is_binary(digest) and Regex.match?(~r/^[0-9a-f]{64}$/, digest) and
      is_map(result) and is_binary(result["status"]) and byte_size(result["status"]) <= 128
  end

  defp coordination_issue_fetcher(%State{runner_opts: runner_opts}) when is_list(runner_opts) do
    case Keyword.get(runner_opts, :coordination_issue_fetcher) do
      fetcher when is_function(fetcher, 1) -> fetcher
      _ -> &fetch_coordination_issue/1
    end
  end

  defp coordination_issue_fetcher(_state), do: &fetch_coordination_issue/1

  defp maybe_add_coordination_planner(opts, %State{runner_opts: runner_opts}) when is_list(runner_opts) do
    case Keyword.get(runner_opts, :coordination_planner) do
      planner when is_function(planner, 2) -> Keyword.put(opts, :planner, planner)
      _ -> opts
    end
  end

  defp maybe_add_coordination_planner(opts, _state), do: opts

  defp apply_coordination_result(state, issue_id, execution_id, entry, worker_reason, {:ok, result}) do
    action = result["action"]["decision"]["action"]

    case action do
      "continue" ->
        apply_coordination_continue(
          state,
          issue_id,
          execution_id,
          entry,
          worker_reason,
          result["action"]["decision"]["prompt"]
        )

      "request_review" ->
        apply_coordination_review_handoff(state, issue_id, execution_id, entry)

      "complete" ->
        apply_coordination_complete(state, issue_id, execution_id, entry, result)

      "delegate" ->
        apply_coordination_delegate(
          state,
          issue_id,
          execution_id,
          entry,
          worker_reason,
          result["action"]["decision"],
          "delegate"
        )

      "reconcile" ->
        apply_coordination_delegate(
          state,
          issue_id,
          execution_id,
          entry,
          worker_reason,
          result["action"]["decision"],
          "reconcile"
        )

      "block" ->
        apply_coordination_block(state, issue_id, execution_id, entry, result["action"]["decision"]["reason"])

      _ ->
        block_issue_from_entry(state, issue_id, entry, "coordination returned an unsupported action")
    end
  end

  defp apply_coordination_result(state, issue_id, _execution_id, entry, _worker_reason, {:error, reason}) do
    block_issue_from_entry(state, issue_id, entry, "coordination failed closed: #{inspect(reason)}")
  end

  defp apply_coordination_complete(state, issue_id, execution_id, entry, result) do
    case completion_eligibility_check(state, entry.issue) do
      {:ok, %{"status" => "eligible", "candidate" => candidate}} ->
        if completion_candidate_matches_action?(result, candidate) do
          record_qualified_completion(state, issue_id, execution_id, entry)
        else
          block_coordination_completion(state, issue_id, execution_id, entry, "completion candidate changed after planning")
        end

      {:ok, _result} ->
        block_coordination_completion(state, issue_id, execution_id, entry, "completion evidence is not eligible")

      {:error, reason} ->
        block_coordination_completion(
          state,
          issue_id,
          execution_id,
          entry,
          "completion check failed closed: #{inspect(reason)}"
        )
    end
  end

  defp completion_eligibility_check(%State{runner_opts: runner_opts}, issue) do
    case Keyword.get(runner_opts, :coordination_eligibility_check) do
      check when is_function(check, 2) -> check.(issue, "complete")
      _ -> Eligibility.check(issue, "complete")
    end
  end

  defp completion_candidate_matches_action?(result, candidate) when is_map(result) and is_binary(candidate) do
    evidence = get_in(result, ["action", "context", "evidence"])

    Enum.any?(evidence || [], fn item ->
      item["kind"] == "candidate" and item["status"] == "independently_reproduced" and
        item["ref"] == "candidate:" <> candidate
    end)
  end

  defp completion_candidate_matches_action?(_result, _candidate), do: false

  defp record_qualified_completion(state, issue_id, execution_id, entry) do
    case Store.transition(
           Config.settings!().coordination.state_root,
           issue_id,
           execution_id,
           "completed",
           execution_id
         ) do
      {:ok, _record, _disposition} ->
        state
        |> complete_issue(issue_id)
        |> then(&%{&1 | claimed: MapSet.delete(&1.claimed, issue_id)})

      {:error, reason} ->
        block_issue_from_entry(state, issue_id, entry, "unable to record qualified completion: #{inspect(reason)}")
    end
  end

  defp block_coordination_completion(state, issue_id, execution_id, entry, reason) do
    case Store.transition(
           Config.settings!().coordination.state_root,
           issue_id,
           execution_id,
           "blocked",
           execution_id
         ) do
      {:ok, _record, _disposition} ->
        block_issue_from_entry(state, issue_id, entry, reason)

      {:error, transition_reason} ->
        block_issue_from_entry(
          state,
          issue_id,
          entry,
          "#{reason}; unable to persist blocked completion: #{inspect(transition_reason)}"
        )
    end
  end

  defp apply_coordination_continue(state, issue_id, execution_id, entry, worker_reason, prompt) do
    case Store.transition(
           Config.settings!().coordination.state_root,
           issue_id,
           execution_id,
           "dispatched",
           execution_id
         ) do
      {:ok, _record, _disposition} ->
        state = schedule_coordination_followup(state, issue_id, entry, worker_reason, prompt, nil, execution_id)
        block_unscheduled_coordination_action(state, issue_id, execution_id)

      {:error, reason} ->
        block_issue_from_entry(state, issue_id, entry, "unable to record coordination dispatch: #{inspect(reason)}")
    end
  end

  defp apply_coordination_delegate(state, issue_id, execution_id, entry, worker_reason, decision, action) do
    message_id = execution_id <> ":" <> action
    settings = Config.settings!().coordination
    target_role = decision["target_agent"]

    message = %{
      "message_id" => message_id,
      "assignment_id" => issue_id,
      "sender_execution_id" => execution_id,
      "recipient_role" => target_role,
      "recipient_assignment_id" => issue_id,
      "type" => "task_request",
      "payload" => %{
        "source_action_id" => execution_id,
        "source_role" => settings.role,
        "prompt" => decision["prompt"],
        "expected_result" => decision["expected_result"],
        "scope" => decision["proposed_scope"],
        "evidence_refs" => decision["evidence_refs"]
      },
      "evidence_refs" => decision["evidence_refs"],
      "policy_version" => "coordination-policy-v1"
    }

    allowed_targets =
      cond do
        settings.delegation_targets != [] -> settings.delegation_targets
        settings.allow_coding_delegation -> [settings.role]
        true -> []
      end

    with true <- target_role in allowed_targets,
         {:ok, _message, _disposition} <- Store.record_message(settings.state_root, issue_id, message),
         {:ok, _action, _disposition} <-
           Store.transition(settings.state_root, issue_id, execution_id, "dispatched", execution_id) do
      if target_role == settings.role do
        prompt = delegated_coding_prompt(message_id, decision)

        state =
          schedule_coordination_followup(
            state,
            issue_id,
            entry,
            worker_reason,
            prompt,
            message_id,
            execution_id
          )

        block_unscheduled_coordination_action(state, issue_id, execution_id)
      else
        hold_issue_for_delegation(state, issue_id, entry, message_id, target_role)
      end
    else
      false ->
        block_issue_from_entry(state, issue_id, entry, "delegation is disabled or target is unauthorized")

      {:error, reason} ->
        block_issue_from_entry(state, issue_id, entry, "unable to persist delegated task: #{inspect(reason)}")
    end
  end

  defp hold_issue_for_delegation(state, issue_id, entry, message_id, target_role) do
    error = "delegation #{message_id} queued for role #{target_role}; awaiting its eligible Symphony lane"

    blocked_entry = %{
      issue_id: issue_id,
      identifier: Map.get(entry, :identifier, issue_id),
      issue: Map.get(entry, :issue),
      worker_host: Map.get(entry, :worker_host),
      workspace_path: Map.get(entry, :workspace_path),
      session_id: running_entry_session_id(entry),
      coordination_message_id: message_id,
      error: error,
      blocked_at: DateTime.utc_now()
    }

    %{
      state
      | running: Map.delete(state.running, issue_id),
        retry_attempts: Map.delete(state.retry_attempts, issue_id),
        claimed: MapSet.put(state.claimed, issue_id),
        blocked: Map.put(state.blocked, issue_id, blocked_entry)
    }
  end

  defp hold_completed_delegation(state, issue_id, entry) do
    message_id = Map.get(entry, :coordination_message_id)

    blocked_entry = %{
      issue_id: issue_id,
      identifier: Map.get(entry, :identifier, issue_id),
      issue: Map.get(entry, :issue),
      worker_host: Map.get(entry, :worker_host),
      workspace_path: Map.get(entry, :workspace_path),
      session_id: running_entry_session_id(entry),
      coordination_message_id: message_id,
      error: "delegated task complete; awaiting originating coordinator",
      blocked_at: DateTime.utc_now()
    }

    %{
      state
      | running: Map.delete(state.running, issue_id),
        retry_attempts: Map.delete(state.retry_attempts, issue_id),
        claimed: MapSet.put(state.claimed, issue_id),
        blocked: Map.put(state.blocked, issue_id, blocked_entry)
    }
  end

  defp delegated_coding_prompt(message_id, decision) do
    scope = Enum.join(decision["proposed_scope"], ", ")
    references = Enum.join(decision["evidence_refs"], ", ")

    """
    Delegated coding task #{message_id}:

    #{decision["prompt"]}

    Expected result: #{decision["expected_result"]}
    Authorized scope: #{scope}
    Evidence to inspect: #{if references == "", do: "none", else: references}

    Work within the existing assignment and workflow policy. Do not widen its scope or perform review,
    staging, integration, publication, or deployment actions.
    """
    |> String.trim()
  end

  defp schedule_coordination_followup(state, issue_id, entry, reason, prompt, message_id, action_id)

  defp schedule_coordination_followup(state, issue_id, entry, :normal, prompt, message_id, action_id) do
    schedule_normal_continuation(
      state,
      issue_id,
      entry,
      running_entry_session_id(entry),
      prompt,
      message_id,
      action_id
    )
  end

  defp schedule_coordination_followup(state, issue_id, entry, reason, prompt, _message_id, _action_id) do
    retry_agent_down(state, issue_id, entry, running_entry_session_id(entry), reason, prompt)
  end

  defp apply_coordination_review_handoff(state, issue_id, execution_id, entry) do
    case Store.transition(
           Config.settings!().coordination.state_root,
           issue_id,
           execution_id,
           "completed",
           nil
         ) do
      {:ok, _record, _disposition} ->
        state = complete_issue(state, issue_id)
        %{state | claimed: MapSet.delete(state.claimed, issue_id)}

      {:error, reason} ->
        block_issue_from_entry(state, issue_id, entry, "unable to record reviewer handoff: #{inspect(reason)}")
    end
  end

  defp apply_coordination_block(state, issue_id, execution_id, entry, reason) do
    _ = Store.transition(Config.settings!().coordination.state_root, issue_id, execution_id, "blocked", nil)
    block_issue_from_entry(state, issue_id, entry, "coordination blocked assignment: #{reason}")
  end

  defp block_unscheduled_coordination_action(state, issue_id, execution_id) do
    if Map.has_key?(state.retry_attempts, issue_id) do
      state
    else
      _ = Store.transition(Config.settings!().coordination.state_root, issue_id, execution_id, "blocked", nil)
      state
    end
  end

  defp schedule_normal_continuation(
         state,
         issue_id,
         running_entry,
         session_id,
         coordination_prompt \\ nil,
         coordination_message_id \\ nil,
         coordination_action_id \\ nil
       ) do
    prior_attempt = Map.get(state.continuation_attempts, issue_id, 0)

    case Workspace.record_continuation_attempt(running_entry.issue, prior_attempt) do
      {:ok, attempt} ->
        _ = Workspace.clear_failure_attempts(running_entry.issue)
        max_attempts = Config.settings!().agent.max_continuation_retries

        Logger.info("Agent task completed for issue_id=#{issue_id} session_id=#{session_id}; scheduling active-state continuation check attempt=#{attempt} limit=#{max_attempts}")

        state
        |> put_continuation_attempt(issue_id, attempt)
        |> complete_issue(issue_id)
        |> schedule_issue_retry(issue_id, 1, %{
          identifier: running_entry.identifier,
          issue_url: running_entry.issue.url,
          session_id: session_id,
          delay_type: :continuation,
          coordination_prompt: coordination_prompt,
          coordination_message_id: coordination_message_id,
          coordination_action_id: coordination_action_id,
          worker_host: Map.get(running_entry, :worker_host),
          workspace_path: Map.get(running_entry, :workspace_path)
        })

      {:error, reason} ->
        block_issue_from_entry(state, issue_id, running_entry, "unable to persist continuation budget: #{inspect(reason)}")
    end
  end

  defp handle_abnormal_agent_down({:workspace_hook_skipped, reason}, state, issue_id, running_entry, session_id) do
    Logger.info("Agent dispatch skipped before Codex for #{issue_context(running_entry.issue)} session_id=#{session_id} reason=#{inspect(reason)}")
    release_issue_claim(state, issue_id)
  end

  defp handle_abnormal_agent_down(reason, state, issue_id, running_entry, session_id) do
    if input_required_blocker?(running_entry) do
      block_input_required_agent_down(state, issue_id, running_entry, session_id, reason)
    else
      retry_agent_down(state, issue_id, running_entry, session_id, reason)
    end
  end

  defp block_input_required_agent_down(state, issue_id, running_entry, session_id, reason) do
    error = blocker_error(running_entry, "agent exited: #{inspect(reason)}")

    Logger.warning("Agent task blocked for issue_id=#{issue_id} issue_identifier=#{running_entry.identifier} session_id=#{session_id}: #{error}")

    block_issue_from_entry(state, issue_id, running_entry, error)
  end

  defp retry_agent_down(state, issue_id, running_entry, session_id, reason, coordination_prompt \\ nil) do
    Logger.warning("Agent task exited for issue_id=#{issue_id} session_id=#{session_id} reason=#{inspect(reason)}; scheduling retry")

    next_attempt = next_retry_attempt_from_running(running_entry)

    retry_failure(
      state,
      issue_id,
      next_attempt,
      %{
        identifier: running_entry.identifier,
        issue_url: running_entry.issue.url,
        error: "agent exited: #{inspect(reason)}",
        coordination_prompt: coordination_prompt,
        worker_host: Map.get(running_entry, :worker_host),
        workspace_path: Map.get(running_entry, :workspace_path)
      },
      running_entry
    )
  end

  defp maybe_dispatch(%State{} = state) do
    state =
      state
      |> reconcile_running_issues()
      |> reconcile_blocked_issues()

    with :ok <- Config.validate!(),
         {:ok, issues} <- Tracker.fetch_issues_by_states(Config.settings!().tracker.active_states),
         true <- available_slots(state) > 0 do
      choose_issues(issues, state)
    else
      {:error, :missing_linear_api_token} ->
        Logger.error("Tracker API token missing in WORKFLOW.md")
        state

      {:error, :missing_linear_project_slug} ->
        Logger.error("Tracker project scope missing in WORKFLOW.md")
        state

      {:error, :missing_tracker_kind} ->
        Logger.error("Tracker kind missing in WORKFLOW.md")

        state

      {:error, {:unsupported_tracker_kind, kind}} ->
        Logger.error("Unsupported tracker kind in WORKFLOW.md: #{inspect(kind)}")

        state

      {:error, {:invalid_workflow_config, message}} ->
        Logger.error("Invalid WORKFLOW.md config: #{message}")
        state

      {:error, {:missing_workflow_file, path, reason}} ->
        Logger.error("Missing WORKFLOW.md at #{path}: #{inspect(reason)}")
        state

      {:error, :workflow_front_matter_not_a_map} ->
        Logger.error("Failed to parse WORKFLOW.md: workflow front matter must decode to a map")
        state

      {:error, {:workflow_parse_error, reason}} ->
        Logger.error("Failed to parse WORKFLOW.md: #{inspect(reason)}")
        state

      {:error, reason} ->
        Logger.error("Failed to fetch from issue tracker: #{inspect(reason)}")
        state

      false ->
        state
    end
  end

  defp reconcile_running_issues(%State{} = state) do
    state = reconcile_stalled_running_issues(state)
    running_ids = Map.keys(state.running)

    if running_ids == [] do
      state
    else
      case Tracker.fetch_issues_by_ids(running_ids) do
        {:ok, issues} ->
          issues
          |> reconcile_running_issue_states(
            state,
            active_state_set(),
            terminal_state_set()
          )
          |> reconcile_missing_running_issue_ids(running_ids, issues)

        {:error, reason} ->
          Logger.debug("Failed to refresh running issue states: #{inspect(reason)}; keeping active workers")

          state
      end
    end
  end

  defp reconcile_blocked_issues(%State{} = state) do
    blocked_ids = Map.keys(state.blocked)

    if blocked_ids == [] do
      state
    else
      case Tracker.fetch_issues_by_ids(blocked_ids) do
        {:ok, issues} ->
          issues
          |> reconcile_blocked_issue_states(
            state,
            active_state_set(),
            terminal_state_set()
          )
          |> reconcile_missing_blocked_issue_ids(blocked_ids, issues)

        {:error, reason} ->
          Logger.debug("Failed to refresh blocked issue states: #{inspect(reason)}; keeping blocked issues")

          state
      end
    end
  end

  @doc false
  @spec reconcile_issue_states_for_test([Issue.t()], term()) :: term()
  def reconcile_issue_states_for_test(issues, %State{} = state) when is_list(issues) do
    reconcile_running_issue_states(issues, state, active_state_set(), terminal_state_set())
  end

  def reconcile_issue_states_for_test(issues, state) when is_list(issues) do
    reconcile_running_issue_states(issues, state, active_state_set(), terminal_state_set())
  end

  @doc false
  @spec reconcile_blocked_issue_states_for_test([Issue.t()], term()) :: term()
  def reconcile_blocked_issue_states_for_test(issues, %State{} = state) when is_list(issues) do
    reconcile_blocked_issue_states(issues, state, active_state_set(), terminal_state_set())
  end

  @doc false
  @spec handle_retry_issue_lookup_for_test(Issue.t(), term(), String.t(), non_neg_integer(), map()) ::
          term()
  def handle_retry_issue_lookup_for_test(%Issue{} = issue, %State{} = state, issue_id, attempt, metadata)
      when is_binary(issue_id) and is_integer(attempt) and attempt >= 0 and is_map(metadata) do
    {:noreply, updated_state} = handle_retry_issue_lookup(issue, state, issue_id, attempt, metadata)
    updated_state
  end

  @doc false
  @spec should_dispatch_issue_for_test(Issue.t(), term()) :: boolean()
  def should_dispatch_issue_for_test(%Issue{} = issue, %State{} = state) do
    should_dispatch_issue?(issue, state, active_state_set(), terminal_state_set())
  end

  @doc false
  @spec coordination_dispatch_preflight_for_test(String.t(), String.t() | nil) ::
          :ok | {:error, String.t()}
  def coordination_dispatch_preflight_for_test(assignment_id, coordination_action_id)
      when is_binary(assignment_id) and (is_binary(coordination_action_id) or is_nil(coordination_action_id)) do
    coordination_dispatch_preflight(assignment_id, coordination_action_id)
  end

  @spec pending_delegation_for_test(Issue.t()) :: :none | {:ok, map(), String.t()} | {:error, term()}
  def pending_delegation_for_test(%Issue{} = issue), do: pending_delegation(issue)

  @doc false
  @spec revalidate_issue_for_dispatch_for_test(Issue.t(), ([String.t()] -> term())) ::
          {:ok, Issue.t()} | {:skip, Issue.t() | :missing} | {:error, term()}
  def revalidate_issue_for_dispatch_for_test(%Issue{} = issue, issue_fetcher)
      when is_function(issue_fetcher, 1) do
    revalidate_issue_for_dispatch(issue, issue_fetcher, terminal_state_set())
  end

  @doc false
  @spec sort_issues_for_dispatch_for_test([Issue.t()]) :: [Issue.t()]
  def sort_issues_for_dispatch_for_test(issues) when is_list(issues) do
    sort_issues_for_dispatch(issues)
  end

  @doc false
  @spec select_worker_host_for_test(term(), String.t() | nil) :: String.t() | nil | :no_worker_capacity
  def select_worker_host_for_test(%State{} = state, preferred_worker_host) do
    select_worker_host(state, preferred_worker_host)
  end

  defp reconcile_running_issue_states([], state, _active_states, _terminal_states), do: state

  defp reconcile_running_issue_states([issue | rest], state, active_states, terminal_states) do
    reconcile_running_issue_states(
      rest,
      reconcile_issue_state(issue, state, active_states, terminal_states),
      active_states,
      terminal_states
    )
  end

  defp reconcile_issue_state(%Issue{} = issue, state, active_states, terminal_states) do
    cond do
      terminal_issue_state?(issue.state, terminal_states) ->
        Logger.info("Issue moved to terminal state: #{issue_context(issue)} state=#{issue.state}; stopping active agent")

        terminate_running_issue(state, issue.id, true)

      !issue_routable?(issue) ->
        Logger.info("Issue no longer routed to this worker: #{issue_context(issue)} assignee=#{inspect(issue.assignee_id)}; stopping active agent")

        terminate_running_issue(state, issue.id, false)

      active_issue_state?(issue.state, active_states) ->
        refresh_running_issue_state(state, issue)

      true ->
        Logger.info("Issue moved to non-active state: #{issue_context(issue)} state=#{issue.state}; stopping active agent")

        terminate_running_issue(state, issue.id, false)
    end
  end

  defp reconcile_issue_state(_issue, state, _active_states, _terminal_states), do: state

  defp reconcile_blocked_issue_states([], state, _active_states, _terminal_states), do: state

  defp reconcile_blocked_issue_states([issue | rest], state, active_states, terminal_states) do
    reconcile_blocked_issue_states(
      rest,
      reconcile_blocked_issue_state(issue, state, active_states, terminal_states),
      active_states,
      terminal_states
    )
  end

  defp reconcile_blocked_issue_state(%Issue{} = issue, state, active_states, terminal_states) do
    cond do
      terminal_issue_state?(issue.state, terminal_states) ->
        Logger.info("Blocked issue moved to terminal state: #{issue_context(issue)} state=#{issue.state}; releasing block")
        cleanup_issue_workspace(issue, Map.get(state.blocked, issue.id, %{}))
        release_issue_claim(state, issue.id)

      !issue_routable?(issue) ->
        Logger.info("Blocked issue no longer routed to this worker: #{issue_context(issue)} assignee=#{inspect(issue.assignee_id)}; releasing block")
        release_issue_claim(state, issue.id)

      active_issue_state?(issue.state, active_states) ->
        refresh_blocked_issue_state(state, issue)

      true ->
        Logger.info("Blocked issue moved to non-active state: #{issue_context(issue)} state=#{issue.state}; releasing block")
        release_issue_claim(state, issue.id)
    end
  end

  defp reconcile_blocked_issue_state(_issue, state, _active_states, _terminal_states), do: state

  defp reconcile_missing_running_issue_ids(%State{} = state, requested_issue_ids, issues)
       when is_list(requested_issue_ids) and is_list(issues) do
    visible_issue_ids =
      issues
      |> Enum.flat_map(fn
        %Issue{id: issue_id} when is_binary(issue_id) -> [issue_id]
        _ -> []
      end)
      |> MapSet.new()

    Enum.reduce(requested_issue_ids, state, fn issue_id, state_acc ->
      if MapSet.member?(visible_issue_ids, issue_id) do
        state_acc
      else
        log_missing_running_issue(state_acc, issue_id)
        terminate_running_issue(state_acc, issue_id, false)
      end
    end)
  end

  defp reconcile_missing_running_issue_ids(state, _requested_issue_ids, _issues), do: state

  defp reconcile_missing_blocked_issue_ids(%State{} = state, requested_issue_ids, issues)
       when is_list(requested_issue_ids) and is_list(issues) do
    visible_issue_ids =
      issues
      |> Enum.flat_map(fn
        %Issue{id: issue_id} when is_binary(issue_id) -> [issue_id]
        _ -> []
      end)
      |> MapSet.new()

    Enum.reduce(requested_issue_ids, state, fn issue_id, state_acc ->
      if MapSet.member?(visible_issue_ids, issue_id) do
        state_acc
      else
        Logger.info("Blocked issue no longer visible during state refresh: issue_id=#{issue_id}; releasing block")
        release_issue_claim(state_acc, issue_id)
      end
    end)
  end

  defp reconcile_missing_blocked_issue_ids(state, _requested_issue_ids, _issues), do: state

  defp log_missing_running_issue(%State{} = state, issue_id) when is_binary(issue_id) do
    case Map.get(state.running, issue_id) do
      %{identifier: identifier} ->
        Logger.info("Issue no longer visible during running-state refresh: issue_id=#{issue_id} issue_identifier=#{identifier}; stopping active agent")

      _ ->
        Logger.info("Issue no longer visible during running-state refresh: issue_id=#{issue_id}; stopping active agent")
    end
  end

  defp log_missing_running_issue(_state, _issue_id), do: :ok

  defp refresh_running_issue_state(%State{} = state, %Issue{} = issue) do
    case Map.get(state.running, issue.id) do
      %{issue: _} = running_entry ->
        %{state | running: Map.put(state.running, issue.id, %{running_entry | issue: issue})}

      _ ->
        state
    end
  end

  defp refresh_blocked_issue_state(%State{} = state, %Issue{} = issue) do
    case Map.get(state.blocked, issue.id) do
      %{coordination_message_id: message_id} when is_binary(message_id) ->
        case completed_specialist_report(issue) do
          {:ok, %{"message_id" => ^message_id}, _entry}
          when is_map_key(state.coordination_pending, issue.id) ->
            update_blocked_issue(state, issue)

          {:ok, %{"message_id" => ^message_id}, entry} ->
            start_specialist_coordination(state, issue, entry)

          {:error, reason} ->
            block_issue_from_entry(
              state,
              issue.id,
              Map.get(state.blocked, issue.id),
              "specialist result invalid: #{inspect(reason)}"
            )

          :none ->
            update_blocked_issue(state, issue)
        end

      %{issue: _} = blocked_entry ->
        %{state | blocked: Map.put(state.blocked, issue.id, %{blocked_entry | issue: issue})}

      _ ->
        state
    end
  end

  defp update_blocked_issue(state, issue),
    do: %{state | blocked: Map.update!(state.blocked, issue.id, &Map.put(&1, :issue, issue))}

  defp outbound_delegation_pending?(assignment_id) do
    settings = Config.settings!().coordination

    case Store.list_messages(settings.state_root, assignment_id) do
      {:ok, messages} ->
        Enum.any?(messages, fn message ->
          message["type"] == "task_request" and message["status"] in ["queued", "delivered"] and
            message["recipient_role"] != settings.role
        end)

      {:error, _reason} ->
        false
    end
  end

  defp terminate_running_issue(%State{} = state, issue_id, cleanup_workspace) do
    case Map.get(state.running, issue_id) do
      nil ->
        release_issue_claim(state, issue_id)

      %{pid: pid, ref: ref, identifier: identifier} = running_entry ->
        state = record_session_completion_totals(state, running_entry)

        stop_running_task(pid, ref, state.task_supervisor)

        if cleanup_workspace do
          cleanup_issue_workspace(Map.get(running_entry, :issue, identifier), running_entry)
        end

        %{
          state
          | running: Map.delete(state.running, issue_id),
            claimed: MapSet.delete(state.claimed, issue_id),
            blocked: Map.delete(state.blocked, issue_id),
            retry_attempts: Map.delete(state.retry_attempts, issue_id),
            continuation_attempts: Map.delete(state.continuation_attempts, issue_id)
        }

      _ ->
        release_issue_claim(state, issue_id)
    end
  end

  defp reconcile_stalled_running_issues(%State{} = state) do
    timeout_ms = Config.settings!().codex.stall_timeout_ms

    cond do
      timeout_ms <= 0 ->
        state

      map_size(state.running) == 0 ->
        state

      true ->
        now = DateTime.utc_now()

        Enum.reduce(state.running, state, fn {issue_id, running_entry}, state_acc ->
          maybe_restart_stalled_issue(state_acc, issue_id, running_entry, now, timeout_ms)
        end)
    end
  end

  defp maybe_restart_stalled_issue(state, issue_id, running_entry, now, timeout_ms) do
    if Map.has_key?(state.blocked, issue_id) do
      state
    else
      restart_stalled_issue(state, issue_id, running_entry, now, timeout_ms)
    end
  end

  defp restart_stalled_issue(state, issue_id, running_entry, now, timeout_ms) do
    elapsed_ms = stall_elapsed_ms(running_entry, now)

    if is_integer(elapsed_ms) and elapsed_ms > timeout_ms do
      identifier = Map.get(running_entry, :identifier, issue_id)
      session_id = running_entry_session_id(running_entry)

      if input_required_blocker?(running_entry) do
        error = blocker_error(running_entry, "stalled for #{elapsed_ms}ms after Codex requested operator input")

        Logger.warning("Issue blocked: issue_id=#{issue_id} issue_identifier=#{identifier} session_id=#{session_id} elapsed_ms=#{elapsed_ms}; #{error}")

        state
        |> record_session_completion_totals(running_entry)
        |> stop_and_block_issue(issue_id, running_entry, error)
      else
        Logger.warning("Issue stalled: issue_id=#{issue_id} issue_identifier=#{identifier} session_id=#{session_id} elapsed_ms=#{elapsed_ms}; restarting with backoff")

        next_attempt = next_retry_attempt_from_running(running_entry)

        state
        |> terminate_running_issue(issue_id, false)
        |> retry_failure(
          issue_id,
          next_attempt,
          %{
            identifier: identifier,
            issue_url: running_entry.issue.url,
            error: "stalled for #{elapsed_ms}ms without codex activity"
          },
          running_entry
        )
      end
    else
      state
    end
  end

  defp stall_elapsed_ms(running_entry, now) do
    running_entry
    |> last_activity_timestamp()
    |> case do
      %DateTime{} = timestamp ->
        max(0, DateTime.diff(now, timestamp, :millisecond))

      _ ->
        nil
    end
  end

  defp last_activity_timestamp(running_entry) when is_map(running_entry) do
    Map.get(running_entry, :last_codex_timestamp) || Map.get(running_entry, :started_at)
  end

  defp last_activity_timestamp(_running_entry), do: nil

  defp input_required_blocker?(running_entry) when is_map(running_entry) do
    Map.get(running_entry, :last_codex_event) in [:turn_input_required, :approval_required] or
      not is_nil(input_required_completion_outcome(Map.get(running_entry, :completion))) or
      codex_message_method(Map.get(running_entry, :last_codex_message)) ==
        "mcpServer/elicitation/request"
  end

  defp input_required_blocker?(_running_entry), do: false

  defp input_required_completion_outcome(completion) when is_map(completion) do
    outcome = Map.get(completion, :outcome) || Map.get(completion, "outcome")
    normalize_input_required_outcome(outcome)
  end

  defp input_required_completion_outcome(_completion), do: nil

  defp normalize_input_required_outcome(outcome)
       when outcome in [:input_required, :needs_input, :approval_required],
       do: outcome

  defp normalize_input_required_outcome(outcome) when is_binary(outcome) do
    case outcome do
      "input_required" -> :input_required
      "needs_input" -> :needs_input
      "approval_required" -> :approval_required
      _ -> nil
    end
  end

  defp normalize_input_required_outcome(_outcome), do: nil

  defp blocker_error(running_entry, fallback) when is_map(running_entry) do
    codex_event_blocker_error(Map.get(running_entry, :last_codex_event)) ||
      completion_blocker_error(Map.get(running_entry, :completion)) ||
      codex_message_blocker_error(Map.get(running_entry, :last_codex_message)) ||
      fallback
  end

  defp blocker_error(_running_entry, fallback), do: fallback

  defp codex_event_blocker_error(:turn_input_required), do: "codex turn requires operator input"
  defp codex_event_blocker_error(:approval_required), do: "codex turn requires approval"
  defp codex_event_blocker_error(_event), do: nil

  defp completion_blocker_error(completion) do
    case input_required_completion_outcome(completion) do
      outcome when outcome in [:input_required, :needs_input] -> "codex turn requires operator input"
      :approval_required -> "codex turn requires approval"
      nil -> nil
    end
  end

  defp codex_message_blocker_error(message) do
    if codex_message_method(message) == "mcpServer/elicitation/request" do
      "codex MCP elicitation requires operator input"
    end
  end

  defp codex_message_method(%{message: %{"method" => method}}) when is_binary(method), do: method
  defp codex_message_method(%{message: %{method: method}}) when is_binary(method), do: method
  defp codex_message_method(%{"method" => method}) when is_binary(method), do: method
  defp codex_message_method(%{method: method}) when is_binary(method), do: method
  defp codex_message_method(_message), do: nil

  defp terminate_task(pid, task_supervisor) when is_pid(pid) do
    case Task.Supervisor.terminate_child(task_supervisor, pid) do
      :ok ->
        :ok

      {:error, :not_found} ->
        Process.exit(pid, :shutdown)
    end
  end

  defp terminate_task(_pid, _task_supervisor), do: :ok

  defp stop_running_task(pid, ref, task_supervisor) do
    if is_pid(pid) do
      terminate_task(pid, task_supervisor)
    end

    if is_reference(ref) do
      Process.demonitor(ref, [:flush])
    end

    :ok
  end

  defp stop_and_block_issue(%State{} = state, issue_id, running_entry, error) do
    stop_running_task(
      Map.get(running_entry, :pid),
      Map.get(running_entry, :ref),
      state.task_supervisor
    )

    block_issue_from_entry(state, issue_id, running_entry, error)
  end

  defp continuation_limit_reached?(%State{} = state, issue_id) do
    max(
      Map.get(state.continuation_attempts, issue_id, 0),
      Workspace.continuation_attempts(issue_id)
    ) >
      Config.settings!().agent.max_continuation_retries
  end

  defp block_continuation_limit_retry(%State{} = state, %Issue{} = issue, metadata) do
    attempt = Map.get(state.continuation_attempts, issue.id, 0)
    max_attempts = Config.settings!().agent.max_continuation_retries

    error =
      "continuation limit reached after #{max_attempts} consecutive continuation retries without the issue leaving an active state"

    Logger.warning("Agent continuation stopped for #{issue_context(issue)} session_id=#{metadata[:session_id] || "n/a"} attempt=#{attempt} limit=#{max_attempts}; blocking issue")

    running_entry = %{
      identifier: issue.identifier,
      issue: issue,
      worker_host: metadata[:worker_host],
      workspace_path: metadata[:workspace_path],
      session_id: metadata[:session_id]
    }

    {:noreply, block_issue_from_entry(state, issue.id, running_entry, error)}
  end

  defp block_issue_from_entry(%State{} = state, issue_id, running_entry, error) do
    quarantine_target = Map.get(running_entry, :issue) || Map.get(running_entry, :identifier) || issue_id
    worker_host = Map.get(running_entry, :worker_host)

    case Workspace.quarantine_issue(quarantine_target, error, worker_host) do
      :ok -> :ok
      {:error, reason} -> Logger.error("Failed to persist issue quarantine issue_id=#{issue_id}: #{inspect(reason)}")
    end

    blocked_entry = %{
      issue_id: issue_id,
      identifier: Map.get(running_entry, :identifier, issue_id),
      issue: Map.get(running_entry, :issue),
      worker_host: Map.get(running_entry, :worker_host),
      workspace_path: Map.get(running_entry, :workspace_path),
      session_id: running_entry_session_id(running_entry),
      error: error,
      blocked_at: DateTime.utc_now(),
      last_codex_message: Map.get(running_entry, :last_codex_message),
      last_codex_event: Map.get(running_entry, :last_codex_event),
      last_codex_timestamp: Map.get(running_entry, :last_codex_timestamp)
    }

    %{
      state
      | running: Map.delete(state.running, issue_id),
        retry_attempts: Map.delete(state.retry_attempts, issue_id),
        claimed: MapSet.put(state.claimed, issue_id),
        blocked: Map.put(state.blocked, issue_id, blocked_entry)
    }
  end

  defp choose_issues(issues, state) do
    active_states = active_state_set()
    terminal_states = terminal_state_set()

    issues
    |> sort_issues_for_dispatch()
    |> Enum.reduce(state, fn issue, state_acc ->
      dispatch_or_recover_issue(issue, state_acc, active_states, terminal_states)
    end)
  end

  defp dispatch_or_recover_issue(issue, %State{retry_attempts: retries} = state, _active_states, _terminal_states)
       when is_map_key(retries, issue.id),
       do: state

  defp dispatch_or_recover_issue(issue, state, active_states, terminal_states) do
    case coordination_completion_state(issue) do
      :completed ->
        state
        |> complete_issue(issue.id)
        |> then(&%{&1 | claimed: MapSet.delete(&1.claimed, issue.id)})

      {:error, reason} ->
        block_issue_from_entry(state, issue.id, issue_entry(issue), "coordination state unreadable: #{inspect(reason)}")

      :not_completed ->
        dispatch_or_recover_incomplete_issue(issue, state, active_states, terminal_states)
    end
  end

  defp dispatch_or_recover_incomplete_issue(issue, state, active_states, terminal_states) do
    case pending_delegation(issue) do
      {:ok, message, action_id} ->
        dispatch_pending_delegation(state, issue, message, action_id)

      :none ->
        dispatch_without_delegation(state, issue, active_states, terminal_states)

      {:error, reason} ->
        block_issue_from_entry(
          state,
          issue.id,
          issue_entry(issue),
          "delegation state unreadable: #{inspect(reason)}"
        )
    end
  end

  defp coordination_completion_state(%Issue{id: issue_id}) do
    settings = Config.settings!().coordination

    if settings.enabled do
      case Store.list_actions(settings.state_root, issue_id) do
        {:ok, actions} ->
          completed_coordination_action?(actions)

        {:error, reason} ->
          {:error, reason}
      end
    else
      :not_completed
    end
  end

  defp completed_coordination_action?(actions) do
    if Enum.any?(actions, &(&1["status"] == "completed" and get_in(&1, ["decision", "action"]) == "complete")),
      do: :completed,
      else: :not_completed
  end

  defp dispatch_pending_delegation(state, issue, message, action_id) do
    state = release_completed_delegation_hold(state, issue.id, message["message_id"])
    dispatchable? = should_dispatch_issue?(issue, state, active_state_set(), terminal_state_set())

    if dispatchable? and eligible_for_dispatch?(issue) do
      dispatch_issue(
        state,
        issue,
        nil,
        nil,
        delegated_message_prompt(message),
        message["message_id"],
        action_id,
        true
      )
    else
      state
    end
  end

  defp release_completed_delegation_hold(state, issue_id, new_message_id) do
    case Map.get(state.blocked, issue_id) do
      %{coordination_message_id: old_message_id}
      when is_binary(old_message_id) and old_message_id != new_message_id ->
        if acknowledged_message?(issue_id, old_message_id),
          do: release_issue_claim(state, issue_id),
          else: state

      _ ->
        state
    end
  end

  defp acknowledged_message?(assignment_id, message_id) do
    case Store.list_messages(Config.settings!().coordination.state_root, assignment_id) do
      {:ok, messages} ->
        Enum.any?(messages, &(&1["message_id"] == message_id and &1["status"] == "acknowledged"))

      {:error, _reason} ->
        false
    end
  end

  defp dispatch_without_delegation(state, issue, active_states, terminal_states) do
    case completed_specialist_report(issue) do
      {:ok, _message, execution_entry} ->
        if Map.has_key?(state.coordination_pending, issue.id),
          do: state,
          else: start_specialist_coordination(state, issue, execution_entry)

      :none ->
        dispatch_after_coordination_recovery(state, issue, active_states, terminal_states)

      {:error, reason} ->
        block_issue_from_entry(state, issue.id, issue_entry(issue), "specialist result invalid: #{inspect(reason)}")
    end
  end

  defp dispatch_after_coordination_recovery(state, issue, active_states, terminal_states) do
    case coordination_recovery_action(issue) do
      :clear ->
        dispatch_if_eligible(issue, state, active_states, terminal_states)

      {:pending, status} ->
        if outbound_delegation_pending?(issue.id),
          do: state,
          else: block_issue_from_entry(state, issue.id, issue_entry(issue), recovery_error(status))

      {:error, reason} ->
        block_issue_from_entry(state, issue.id, issue_entry(issue), "coordination state unreadable: #{inspect(reason)}")
    end
  end

  defp recovery_error(status),
    do: "unresolved coordination action after restart (#{status}); operator reconciliation required"

  defp pending_delegation(%Issue{id: assignment_id}) when is_binary(assignment_id) do
    settings = Config.settings!().coordination

    if settings.accept_delegations,
      do: find_pending_delegation(settings, assignment_id),
      else: :none
  end

  defp pending_delegation(_issue), do: :none

  defp find_pending_delegation(settings, assignment_id) do
    with {:ok, messages} <- Store.list_messages(settings.state_root, assignment_id),
         message when is_map(message) <- queued_delegation(messages, settings, assignment_id),
         {:ok, action_id} <- delegation_action_id(message),
         {:ok, %{"request_id" => ^action_id, "status" => "dispatched"}} <-
           Store.recoverable_action(settings.state_root, assignment_id) do
      {:ok, message, action_id}
    else
      nil -> :none
      {:error, reason} -> {:error, reason}
      {:ok, _other_action} -> :none
      _ -> :none
    end
  end

  defp queued_delegation(messages, settings, assignment_id) do
    Enum.find(messages, fn message ->
      message["status"] == "queued" and message["type"] == "task_request" and
        message["recipient_role"] == settings.role and
        message["recipient_assignment_id"] == assignment_id
    end)
  end

  defp delegation_action_id(message) do
    action_id = get_in(message, ["payload", "source_action_id"])

    cond do
      not valid_delegation_payload?(message["payload"]) -> {:error, :invalid_delegation_payload}
      is_binary(action_id) -> {:ok, action_id}
      true -> {:error, :invalid_delegation_payload}
    end
  end

  defp valid_delegation_payload?(payload) when is_map(payload) do
    Enum.sort(Map.keys(payload)) ==
      Enum.sort(["source_action_id", "source_role", "prompt", "expected_result", "scope", "evidence_refs"]) and
      valid_bounded_text?(payload["source_action_id"], 128) and
      valid_bounded_text?(payload["source_role"], 128) and
      valid_bounded_text?(payload["prompt"], 8_000) and
      valid_bounded_text?(payload["expected_result"], 2_000) and
      valid_bounded_text_list?(payload["scope"], 50, 512) and
      valid_bounded_text_list?(payload["evidence_refs"], 30, 256)
  end

  defp valid_delegation_payload?(_payload), do: false

  defp valid_bounded_text?(value, max_bytes) when is_binary(value),
    do: String.valid?(value) and String.trim(value) != "" and byte_size(value) <= max_bytes

  defp valid_bounded_text?(_value, _max_bytes), do: false

  defp valid_bounded_text_list?(values, max_items, max_bytes)
       when is_list(values) and length(values) <= max_items do
    Enum.all?(values, &valid_bounded_text?(&1, max_bytes)) and length(values) == length(Enum.uniq(values))
  end

  defp valid_bounded_text_list?(_values, _max_items, _max_bytes), do: false

  defp delegated_message_prompt(message) do
    payload = message["payload"]
    scope = payload |> Map.get("scope", []) |> Enum.join(", ")
    evidence = message |> Map.get("evidence_refs", []) |> Enum.join(", ")

    """
    Delegated task #{message["message_id"]} from execution #{message["sender_execution_id"]}:

    #{payload["prompt"]}

    Expected result: #{payload["expected_result"]}
    Authorized scope: #{scope}
    Evidence to inspect: #{if evidence == "", do: "none", else: evidence}

    This is a specialist investigation handoff. Return bounded findings and evidence references with
    candidate set to null; the originating coordinator will decide what to do next. Work within this
    lane's existing workflow policy. Do not widen scope or perform review, staging, integration,
    publication, or deployment actions.
    """
    |> String.trim()
  end

  defp completed_specialist_report(%Issue{id: assignment_id}) do
    settings = Config.settings!().coordination

    with true <- settings.enabled,
         {:ok, messages} <- Store.list_messages(settings.state_root, assignment_id),
         {:ok, actions} <- Store.list_actions(settings.state_root, assignment_id),
         {:ok, results} <- Store.list_agent_results(settings.state_root, assignment_id),
         message when is_map(message) <- unprocessed_specialist_message(messages, actions, settings.role),
         {:ok, action_id} <- delegation_action_id(message),
         true <- action_id == get_in(message, ["payload", "source_action_id"]),
         execution_id when is_binary(execution_id) <- message["delivered_by"],
         result_record when is_map(result_record) <- Enum.find(results, &(&1["execution_id"] == execution_id)),
         {:ok, agent_result} <- validated_specialist_result(result_record, assignment_id, message) do
      session_id = get_in(result_record, ["result", "session_id"]) || "n/a"

      entry = %{
        issue: nil,
        identifier: nil,
        execution_id: execution_id,
        session_id: session_id,
        workspace_path: nil,
        coordination_message_id: message["message_id"],
        coordination_trigger: :specialist_report,
        agent_result: %{"status" => "valid", "result" => agent_result},
        codex_total_tokens: get_in(result_record, ["result", "token_total"]) || 0,
        codex_input_tokens: 0,
        codex_output_tokens: 0
      }

      {:ok, message, entry}
    else
      false -> :none
      nil -> :none
      {:error, reason} -> {:error, reason}
      _ -> :none
    end
  end

  defp unprocessed_specialist_message(messages, actions, source_role) do
    messages
    |> Enum.filter(fn message ->
      payload = message["payload"]

      message["status"] == "acknowledged" and message["type"] == "task_request" and
        is_map(payload) and payload["source_role"] == source_role and
        message["recipient_role"] != source_role and is_binary(message["delivered_by"])
    end)
    |> Enum.find(fn message ->
      execution_id = message["delivered_by"]
      source_action_id = get_in(message, ["payload", "source_action_id"])

      Enum.any?(actions, fn action ->
        action["request_id"] == source_action_id and action["status"] == "completed"
      end) and not Enum.any?(actions, &(&1["request_id"] == execution_id))
    end)
  end

  defp validated_specialist_result(result_record, assignment_id, message) do
    agent_result = get_in(result_record, ["result", "result"])
    role = message["recipient_role"]

    cond do
      is_map(agent_result) and agent_result["candidate"] != nil ->
        :none

      is_map(agent_result) and is_binary(role) ->
        case AgentResult.validate(agent_result, assignment_id, [role]) do
          {:ok, validated} -> {:ok, validated}
          _ -> {:error, :invalid_structured_specialist_report}
        end

      true ->
        {:error, :invalid_structured_specialist_report}
    end
  end

  defp start_specialist_coordination(state, issue, entry) do
    entry = %{entry | issue: issue, identifier: issue.identifier}

    case start_coordination_evaluation(state, issue.id, entry, entry.session_id, :normal) do
      {:started, next_state} -> next_state
      {:error, reason} -> block_issue_from_entry(state, issue.id, entry, reason)
    end
  end

  defp release_specialist_hold(state, issue_id, %{coordination_trigger: :specialist_report}) do
    %{
      state
      | blocked: Map.delete(state.blocked, issue_id),
        claimed: MapSet.delete(state.claimed, issue_id)
    }
  end

  defp release_specialist_hold(state, _issue_id, _entry), do: state

  defp dispatch_if_eligible(issue, state, active_states, terminal_states) do
    if should_dispatch_issue?(issue, state, active_states, terminal_states) and eligible_for_dispatch?(issue) do
      dispatch_issue(state, issue)
    else
      log_dispatch_skip(issue, state, active_states, terminal_states)
      state
    end
  end

  defp issue_entry(issue), do: %{issue: issue, identifier: issue.identifier}

  defp coordination_recovery_action(%Issue{id: issue_id}) do
    settings = Config.settings!().coordination

    if settings.enabled do
      case Store.recoverable_action(settings.state_root, issue_id) do
        {:ok, nil} -> :clear
        {:ok, action} -> {:pending, action["status"]}
        {:error, reason} -> {:error, reason}
      end
    else
      :clear
    end
  end

  defp log_dispatch_skip(%Issue{} = issue, %State{} = state, active_states, terminal_states) do
    if active_issue_state?(issue.state, active_states) and
         !terminal_issue_state?(issue.state, terminal_states) do
      log_dispatch_reason(issue, dispatch_skip_reason(issue, state))
    end
  end

  defp dispatch_skip_reason(issue, state) do
    issue_gate_reason(issue) || ownership_gate_reason(issue, state) || capacity_gate_reason(issue, state)
  end

  defp issue_gate_reason(issue) do
    if issue_routable?(issue), do: nil, else: "missing_label_or_required_issue_fields"
  end

  defp ownership_gate_reason(issue, state) do
    cond do
      MapSet.member?(state.claimed, issue.id) ->
        "already_claimed"

      Map.has_key?(state.running, issue.id) ->
        "already_running"

      Map.has_key?(state.blocked, issue.id) or Workspace.quarantined_issue?(issue) ->
        "quarantined_or_blocked"

      true ->
        nil
    end
  end

  defp capacity_gate_reason(issue, state) do
    cond do
      available_slots(state) == 0 -> "no_worker_capacity"
      !state_slots_available?(issue, state.running) -> "no_state_capacity"
      !worker_slots_available?(state) -> "no_worker_capacity"
      true -> nil
    end
  end

  defp log_dispatch_reason(_issue, nil), do: :ok

  defp log_dispatch_reason(issue, reason) do
    Logger.info("Dispatch skipped #{issue_context(issue)} reason_code=#{reason}")
  end

  defp eligible_for_dispatch?(%Issue{} = issue) do
    phase =
      if integration_review_issue?(issue) do
        "integration_review"
      else
        case normalize_issue_state(issue.state) do
          "in progress" -> "resume"
          "in review" -> "review"
          _ -> "dispatch"
        end
      end

    case Eligibility.check(issue, phase) do
      {:ok, %{"status" => "eligible"} = result} ->
        log_eligibility_warnings(issue, phase, result)
        true

      {:ok, %{"status" => status} = result} ->
        Logger.info("Skipping ineligible issue #{issue_context(issue)} phase=#{phase} status=#{status} reasons=#{inspect(Map.get(result, "reasons", []))}")

        false

      {:error, reason} ->
        Logger.warning("Eligibility preflight failed for #{issue_context(issue)} phase=#{phase}: #{inspect(reason)}")

        false
    end
  end

  defp log_eligibility_warnings(%Issue{} = issue, phase, result) do
    Enum.each(Map.get(result, "warnings", []), fn warning ->
      Logger.info("Eligibility notice for #{issue_context(issue)} phase=#{phase}: #{warning}")
    end)
  end

  defp sort_issues_for_dispatch(issues) when is_list(issues) do
    Enum.sort_by(issues, fn
      %Issue{} = issue ->
        {priority_rank(issue.priority), issue_created_at_sort_key(issue), issue.identifier || issue.id || ""}

      _ ->
        {priority_rank(nil), issue_created_at_sort_key(nil), ""}
    end)
  end

  defp priority_rank(priority) when is_integer(priority) and priority in 1..4, do: priority
  defp priority_rank(_priority), do: 5

  defp issue_created_at_sort_key(%Issue{created_at: %DateTime{} = created_at}) do
    DateTime.to_unix(created_at, :microsecond)
  end

  defp issue_created_at_sort_key(%Issue{}), do: 9_223_372_036_854_775_807
  defp issue_created_at_sort_key(_issue), do: 9_223_372_036_854_775_807

  defp should_dispatch_issue?(
         %Issue{} = issue,
         %State{running: running, claimed: claimed, blocked: blocked} = state,
         active_states,
         terminal_states
       ) do
    candidate_issue?(issue, active_states, terminal_states) and
      !MapSet.member?(claimed, issue.id) and
      !Map.has_key?(running, issue.id) and
      !Map.has_key?(blocked, issue.id) and
      !Workspace.quarantined_issue?(issue) and
      available_slots(state) > 0 and
      state_slots_available?(issue, running) and
      worker_slots_available?(state)
  end

  defp should_dispatch_issue?(_issue, _state, _active_states, _terminal_states), do: false

  defp state_slots_available?(%Issue{state: issue_state}, running) when is_map(running) do
    limit = Config.max_concurrent_agents_for_state(issue_state)
    used = running_issue_count_for_state(running, issue_state)
    limit > used
  end

  defp state_slots_available?(_issue, _running), do: false

  defp running_issue_count_for_state(running, issue_state) when is_map(running) do
    normalized_state = normalize_issue_state(issue_state)

    Enum.count(running, fn
      {_id, %{issue: %Issue{state: state_name}}} ->
        normalize_issue_state(state_name) == normalized_state

      _ ->
        false
    end)
  end

  defp candidate_issue?(
         %Issue{
           id: id,
           identifier: identifier,
           title: title,
           state: state_name
         } = issue,
         active_states,
         terminal_states
       )
       when is_binary(id) and is_binary(identifier) and is_binary(title) and is_binary(state_name) do
    Enum.all?([id, identifier, title, state_name], &present_string?/1) and
      issue_routable?(issue) and
      active_issue_state?(state_name, active_states) and
      !terminal_issue_state?(state_name, terminal_states)
  end

  defp candidate_issue?(_issue, _active_states, _terminal_states), do: false

  defp issue_routable?(%Issue{} = issue) do
    Issue.routable?(issue, Config.settings!().tracker.required_labels)
  end

  defp integration_review_issue?(%Issue{} = issue) do
    labels = MapSet.new(Issue.label_names(issue), &String.downcase/1)
    MapSet.subset?(MapSet.new(["symphony-integration", "symphony-integration-review"]), labels)
  end

  defp terminal_issue_state?(state_name, terminal_states) when is_binary(state_name) do
    MapSet.member?(terminal_states, normalize_issue_state(state_name))
  end

  defp terminal_issue_state?(_state_name, _terminal_states), do: false

  defp present_string?(value) when is_binary(value), do: String.trim(value) != ""
  defp present_string?(_value), do: false

  defp active_issue_state?(state_name, active_states) when is_binary(state_name) do
    MapSet.member?(active_states, normalize_issue_state(state_name))
  end

  defp normalize_issue_state(state_name) when is_binary(state_name) do
    String.downcase(String.trim(state_name))
  end

  defp terminal_state_set do
    Config.settings!().tracker.terminal_states
    |> Enum.map(&normalize_issue_state/1)
    |> Enum.filter(&(&1 != ""))
    |> MapSet.new()
  end

  defp active_state_set do
    Config.settings!().tracker.active_states
    |> Enum.map(&normalize_issue_state/1)
    |> Enum.filter(&(&1 != ""))
    |> MapSet.new()
  end

  defp dispatch_issue(
         %State{} = state,
         issue,
         attempt \\ nil,
         preferred_worker_host \\ nil,
         coordination_prompt \\ nil,
         coordination_message_id \\ nil,
         coordination_action_id \\ nil,
         coordination_incoming_delegation \\ false
       ) do
    case coordination_dispatch_preflight(issue.id, coordination_action_id) do
      :ok ->
        case refresh_issue_for_dispatch(issue) do
          {:ok, %Issue{} = refreshed_issue} ->
            do_dispatch_issue(
              state,
              refreshed_issue,
              attempt,
              preferred_worker_host,
              coordination_prompt,
              coordination_message_id,
              coordination_action_id,
              coordination_incoming_delegation
            )

          {:skip, _reason} ->
            state

          {:error, _reason} ->
            state
        end

      {:error, reason} ->
        block_issue_from_entry(state, issue.id, issue_entry(issue), reason)
    end
  end

  defp coordination_dispatch_preflight(assignment_id, coordination_action_id) do
    settings = Config.settings!().coordination

    case Store.recoverable_action(settings.state_root, assignment_id) do
      {:ok, nil} when is_nil(coordination_action_id) ->
        :ok

      {:ok, %{"request_id" => request_id, "status" => "dispatched"}}
      when request_id == coordination_action_id and is_binary(coordination_action_id) ->
        :ok

      {:ok, action} ->
        mark_coordination_action_uncertain(settings.state_root, assignment_id, action)

      {:error, reason} ->
        {:error, "coordination recovery preflight failed: #{inspect(reason)}"}
    end
  end

  defp mark_coordination_action_uncertain(root, assignment_id, action) do
    request_id = action["request_id"]
    execution_id = action["execution_id"]

    case Store.transition(root, assignment_id, request_id, "uncertain", execution_id) do
      {:ok, _record, _disposition} ->
        {:error, "coordination action #{request_id} has an uncertain dispatch outcome; reconcile before retrying"}

      {:error, reason} ->
        {:error, "coordination action #{request_id} requires recovery and could not be marked uncertain: #{inspect(reason)}"}
    end
  end

  defp refresh_issue_for_dispatch(issue) do
    case revalidate_issue_for_dispatch(issue, &Tracker.fetch_issues_by_ids/1, terminal_state_set()) do
      {:ok, %Issue{} = refreshed_issue} ->
        {:ok, refreshed_issue}

      {:skip, :missing} ->
        Logger.info("Skipping dispatch; issue no longer active or visible: #{issue_context(issue)}")
        {:skip, :missing}

      {:skip, %Issue{} = refreshed_issue} ->
        Logger.info("Skipping stale dispatch after issue refresh: #{issue_context(refreshed_issue)} state=#{inspect(refreshed_issue.state)} blocked_by=#{length(refreshed_issue.blocked_by)}")

        {:skip, refreshed_issue}

      {:error, reason} ->
        Logger.warning("Skipping dispatch; issue refresh failed for #{issue_context(issue)}: #{inspect(reason)}")
        {:error, reason}
    end
  end

  defp do_dispatch_issue(
         %State{} = state,
         issue,
         attempt,
         preferred_worker_host,
         coordination_prompt,
         coordination_message_id,
         coordination_action_id,
         coordination_incoming_delegation
       ) do
    continuation_exceeded? =
      Workspace.continuation_attempts(issue) > Config.settings!().agent.max_continuation_retries

    failure_exceeded? =
      Workspace.failure_attempts(issue) > Config.settings!().agent.max_failure_retries

    cond do
      continuation_exceeded? ->
        metadata = %{identifier: issue.identifier, worker_host: preferred_worker_host}
        block_continuation_limit_retry(state, issue, metadata) |> elem(1)

      failure_exceeded? ->
        block_issue_from_entry(
          state,
          issue.id,
          %{issue: issue, identifier: issue.identifier, worker_host: preferred_worker_host},
          "failure retry limit reached after #{Config.settings!().agent.max_failure_retries} retries; reconciliation required"
        )

      true ->
        recipient = self()

        case select_worker_host(state, preferred_worker_host) do
          :no_worker_capacity ->
            Logger.debug("No SSH worker slots available for #{issue_context(issue)} preferred_worker_host=#{inspect(preferred_worker_host)}")
            state

          worker_host ->
            spawn_issue_on_worker_host(
              state,
              issue,
              attempt,
              recipient,
              worker_host,
              %{
                prompt: coordination_prompt,
                message_id: coordination_message_id,
                action_id: coordination_action_id,
                incoming_delegation: coordination_incoming_delegation
              }
            )
        end
    end
  end

  defp spawn_issue_on_worker_host(
         %State{} = state,
         issue,
         attempt,
         recipient,
         worker_host,
         coordination
       ) do
    coordination_prompt = coordination.prompt
    coordination_message_id = coordination.message_id
    coordination_action_id = coordination.action_id
    coordination_incoming_delegation = coordination.incoming_delegation
    execution_id = new_execution_id()

    with :ok <- claim_coordination_message(issue.id, coordination_message_id, execution_id),
         {:ok, pid} <-
           Task.Supervisor.start_child(state.task_supervisor, fn ->
             state.agent_runner.run(
               issue,
               recipient,
               [
                 attempt: attempt,
                 worker_host: worker_host,
                 coordination_prompt: coordination_prompt,
                 coordination_role: Config.settings!().coordination.role,
                 require_agent_result: is_binary(coordination_message_id)
               ] ++ state.runner_opts
             )
           end) do
      ref = Process.monitor(pid)

      Logger.info("Dispatching issue to agent: #{issue_context(issue)} pid=#{inspect(pid)} attempt=#{inspect(attempt)} worker_host=#{worker_host || "local"}")

      running =
        Map.put(state.running, issue.id, %{
          pid: pid,
          ref: ref,
          identifier: issue.identifier,
          issue: issue,
          worker_host: worker_host,
          workspace_path: nil,
          session_id: nil,
          last_codex_message: nil,
          recent_codex_logs: [],
          last_codex_timestamp: nil,
          last_codex_event: nil,
          codex_app_server_pid: nil,
          codex_input_tokens: 0,
          codex_output_tokens: 0,
          codex_total_tokens: 0,
          codex_last_reported_input_tokens: 0,
          codex_last_reported_output_tokens: 0,
          codex_last_reported_total_tokens: 0,
          turn_count: 0,
          execution_id: execution_id,
          coordination_message_id: coordination_message_id,
          coordination_action_id: coordination_action_id,
          coordination_incoming_delegation: coordination_incoming_delegation,
          retry_attempt: normalize_retry_attempt(attempt),
          started_at: DateTime.utc_now()
        })

      %{
        state
        | running: running,
          claimed: MapSet.put(state.claimed, issue.id),
          retry_attempts: Map.delete(state.retry_attempts, issue.id)
      }
    else
      {:error, reason} ->
        handle_worker_spawn_failure(
          state,
          issue,
          attempt,
          worker_host,
          coordination_message_id,
          coordination_action_id,
          reason
        )
    end
  end

  defp handle_worker_spawn_failure(state, issue, _attempt, _worker_host, message_id, action_id, reason)
       when is_binary(message_id) do
    block_delegation_handoff(issue.id, message_id, action_id)
    block_issue_from_entry(state, issue.id, issue_entry(issue), "delegated coding execution could not start: #{inspect(reason)}")
  end

  defp handle_worker_spawn_failure(state, issue, attempt, worker_host, _message_id, _action_id, reason) do
    Logger.error("Unable to spawn agent for #{issue_context(issue)}: #{inspect(reason)}")
    next_attempt = if is_integer(attempt), do: attempt + 1, else: nil

    retry_failure(
      state,
      issue.id,
      next_attempt,
      %{
        identifier: issue.identifier,
        issue_url: issue.url,
        error: "failed to spawn agent: #{inspect(reason)}",
        worker_host: worker_host
      },
      %{issue: issue, identifier: issue.identifier, worker_host: worker_host}
    )
  end

  defp claim_coordination_message(_assignment_id, nil, _execution_id), do: :ok

  defp claim_coordination_message(assignment_id, message_id, execution_id) do
    role = Config.settings!().coordination.role

    case Store.claim_message(
           Config.settings!().coordination.state_root,
           assignment_id,
           message_id,
           role,
           execution_id
         ) do
      {:ok, _message, _disposition} -> :ok
      {:error, reason} -> {:error, reason}
    end
  end

  defp block_delegation_handoff(assignment_id, message_id, action_id) do
    root = Config.settings!().coordination.state_root
    _ = Store.transition_message(root, assignment_id, message_id, "blocked")

    if is_binary(action_id),
      do: Store.transition(root, assignment_id, action_id, "blocked", nil),
      else: :ok
  end

  defp revalidate_issue_for_dispatch(%Issue{id: issue_id}, issue_fetcher, terminal_states)
       when is_binary(issue_id) and is_function(issue_fetcher, 1) do
    case issue_fetcher.([issue_id]) do
      {:ok, [%Issue{} = refreshed_issue | _]} ->
        if retry_candidate_issue?(refreshed_issue, terminal_states) do
          {:ok, refreshed_issue}
        else
          {:skip, refreshed_issue}
        end

      {:ok, []} ->
        {:skip, :missing}

      {:error, reason} ->
        {:error, reason}
    end
  end

  defp revalidate_issue_for_dispatch(issue, _issue_fetcher, _terminal_states), do: {:ok, issue}

  defp complete_issue(%State{} = state, issue_id) do
    %{
      state
      | completed: MapSet.put(state.completed, issue_id),
        retry_attempts: Map.delete(state.retry_attempts, issue_id)
    }
  end

  defp retry_failure(%State{} = state, issue_id, attempt, metadata, issue_entry)
       when is_binary(issue_id) and is_map(metadata) and is_map(issue_entry) do
    requested_retry_number = if is_integer(attempt) and attempt > 0, do: attempt, else: 1
    max_retries = Config.settings!().agent.max_failure_retries
    error = metadata[:error] || "agent attempt failed"
    issue_or_identifier = Map.get(issue_entry, :issue) || Map.get(issue_entry, :identifier, issue_id)

    case Workspace.record_failure_attempt(issue_or_identifier, requested_retry_number - 1) do
      {:error, reason} ->
        quarantine_failure(
          state,
          issue_id,
          issue_entry,
          "unable to persist failure retry budget: #{inspect(reason)}"
        )

      {:ok, retry_number} ->
        apply_failure_retry_budget(
          state,
          issue_id,
          retry_number,
          metadata,
          issue_entry,
          max_retries,
          error
        )
    end
  end

  defp apply_failure_retry_budget(state, issue_id, retry_number, metadata, issue_entry, max_retries, error) do
    cond do
      non_retryable_failure?(error) ->
        quarantine_failure(state, issue_id, issue_entry, "non-retryable host failure: #{error}")

      retry_number > max_retries ->
        quarantine_failure(
          state,
          issue_id,
          issue_entry,
          "failure retry limit reached after #{max_retries} retries; last error: #{error}"
        )

      true ->
        schedule_issue_retry(state, issue_id, retry_number, metadata)
    end
  end

  defp quarantine_failure(%State{} = state, issue_id, issue_entry, error) do
    Logger.error("Quarantining issue_id=#{issue_id} issue_identifier=#{Map.get(issue_entry, :identifier, issue_id)}: #{error}")

    case Map.get(issue_entry, :issue) do
      %Issue{id: linear_issue_id, identifier: identifier} when is_binary(linear_issue_id) ->
        comment = "Symphony quarantined this issue and stopped automatic retries.\n\nReason: #{error}\n\nRe-entry requires reconciling the existing workspace/candidate and passing the lane preflight."

        case LinearClient.add_comment(linear_issue_id, comment) do
          :ok -> :ok
          {:error, reason} -> Logger.error("Failed to write quarantine workpad comment issue_identifier=#{identifier}: #{inspect(reason)}")
        end

      _ ->
        :ok
    end

    block_issue_from_entry(state, issue_id, issue_entry, error)
  end

  defp non_retryable_failure?(reason) do
    normalized = String.downcase(inspect(reason))

    Enum.any?(
      [
        "workspace_hook_failed",
        "workspace_hook_timeout",
        "workspace_prepare_failed",
        "workspace_path_conflict",
        "workspace_bootstrap_incomplete",
        "workspace_unsafe",
        "workspace_base_diverged",
        "workspace_base_is_stale",
        "read-only file system",
        "permission denied",
        "enoent",
        "missing_workflow_file",
        "invalid_workflow_config",
        "missing_linear_project_slug",
        "outside_root",
        "symlink_escape"
      ],
      &String.contains?(normalized, &1)
    )
  end

  defp schedule_issue_retry(%State{} = state, issue_id, attempt, metadata)
       when is_binary(issue_id) and is_map(metadata) do
    previous_retry = Map.get(state.retry_attempts, issue_id, %{attempt: 0})
    next_attempt = if is_integer(attempt), do: attempt, else: previous_retry.attempt + 1
    delay_ms = retry_delay(next_attempt, metadata)
    old_timer = Map.get(previous_retry, :timer_ref)
    retry_token = make_ref()
    due_at_ms = System.monotonic_time(:millisecond) + delay_ms
    identifier = pick_retry_identifier(issue_id, previous_retry, metadata)
    issue_url = pick_retry_issue_url(previous_retry, metadata)
    error = pick_retry_error(previous_retry, metadata)
    worker_host = pick_retry_worker_host(previous_retry, metadata)
    workspace_path = pick_retry_workspace_path(previous_retry, metadata)
    session_id = pick_retry_session_id(previous_retry, metadata)
    coordination_prompt = Map.get(metadata, :coordination_prompt) || Map.get(previous_retry, :coordination_prompt)
    coordination_message_id = Map.get(metadata, :coordination_message_id) || Map.get(previous_retry, :coordination_message_id)
    coordination_action_id = Map.get(metadata, :coordination_action_id) || Map.get(previous_retry, :coordination_action_id)

    if is_reference(old_timer) do
      Process.cancel_timer(old_timer)
    end

    timer_ref = Process.send_after(self(), {:retry_issue, issue_id, retry_token}, delay_ms)

    error_suffix = if is_binary(error), do: " error=#{error}", else: ""

    Logger.warning("Retrying issue_id=#{issue_id} issue_identifier=#{identifier} in #{delay_ms}ms (attempt #{next_attempt})#{error_suffix}")

    %{
      state
      | retry_attempts:
          Map.put(state.retry_attempts, issue_id, %{
            attempt: next_attempt,
            timer_ref: timer_ref,
            retry_token: retry_token,
            due_at_ms: due_at_ms,
            identifier: identifier,
            issue_url: issue_url,
            error: error,
            worker_host: worker_host,
            workspace_path: workspace_path,
            session_id: session_id,
            coordination_prompt: coordination_prompt,
            coordination_message_id: coordination_message_id,
            coordination_action_id: coordination_action_id
          })
    }
  end

  defp pop_retry_attempt_state(%State{} = state, issue_id, retry_token) when is_reference(retry_token) do
    case Map.get(state.retry_attempts, issue_id) do
      %{attempt: attempt, retry_token: ^retry_token} = retry_entry ->
        metadata = %{
          identifier: Map.get(retry_entry, :identifier),
          issue_url: Map.get(retry_entry, :issue_url),
          error: Map.get(retry_entry, :error),
          worker_host: Map.get(retry_entry, :worker_host),
          workspace_path: Map.get(retry_entry, :workspace_path),
          session_id: Map.get(retry_entry, :session_id),
          coordination_prompt: Map.get(retry_entry, :coordination_prompt),
          coordination_message_id: Map.get(retry_entry, :coordination_message_id),
          coordination_action_id: Map.get(retry_entry, :coordination_action_id)
        }

        {:ok, attempt, metadata, %{state | retry_attempts: Map.delete(state.retry_attempts, issue_id)}}

      _ ->
        :missing
    end
  end

  defp handle_retry_issue(%State{} = state, issue_id, attempt, metadata) do
    case Tracker.fetch_issues_by_ids([issue_id]) do
      {:ok, issues} ->
        issues
        |> find_issue_by_id(issue_id)
        |> handle_retry_issue_lookup(state, issue_id, attempt, metadata)

      {:error, reason} ->
        Logger.warning("Retry poll failed for issue_id=#{issue_id} issue_identifier=#{metadata[:identifier] || issue_id}: #{inspect(reason)}")

        {:noreply,
         retry_failure(
           state,
           issue_id,
           attempt + 1,
           Map.merge(metadata, %{error: "retry poll failed: #{inspect(reason)}"}),
           %{identifier: metadata[:identifier] || issue_id}
         )}
    end
  end

  defp handle_retry_issue_lookup(%Issue{} = issue, state, issue_id, attempt, metadata) do
    terminal_states = terminal_state_set()

    cond do
      terminal_issue_state?(issue.state, terminal_states) ->
        Logger.info("Issue state is terminal: issue_id=#{issue_id} issue_identifier=#{issue.identifier} state=#{issue.state}; removing associated workspace")

        cleanup_issue_workspace(issue, metadata)
        {:noreply, release_issue_claim(state, issue_id)}

      retry_candidate_issue?(issue, terminal_states) ->
        if continuation_limit_reached?(state, issue_id) do
          block_continuation_limit_retry(state, issue, metadata)
        else
          handle_active_retry(state, issue, attempt, metadata)
        end

      true ->
        Logger.debug("Issue left active states, removing claim issue_id=#{issue_id} issue_identifier=#{issue.identifier}")

        {:noreply, release_issue_claim(state, issue_id)}
    end
  end

  defp handle_retry_issue_lookup(nil, state, issue_id, _attempt, _metadata) do
    Logger.debug("Issue no longer visible, removing claim issue_id=#{issue_id}")
    {:noreply, release_issue_claim(state, issue_id)}
  end

  defp cleanup_issue_workspace(identifier, worker_host \\ nil)

  defp cleanup_issue_workspace(issue_or_identifier, metadata) when is_map(metadata) do
    if Config.settings!().workspace.cleanup_on_terminal do
      case Map.get(metadata, :workspace_path) do
        workspace_path when is_binary(workspace_path) and workspace_path != "" ->
          Workspace.remove_recorded(workspace_path, Map.get(metadata, :worker_host))

        _ ->
          cleanup_issue_workspace(issue_or_identifier, Map.get(metadata, :worker_host))
      end
    else
      log_retained_terminal_workspace(issue_or_identifier, metadata)
    end
  end

  defp cleanup_issue_workspace(%Issue{} = issue, worker_host) do
    if Config.settings!().workspace.cleanup_on_terminal do
      Workspace.remove_issue_workspaces(issue, worker_host)
    else
      log_retained_terminal_workspace(issue, %{worker_host: worker_host})
    end
  end

  defp cleanup_issue_workspace(identifier, worker_host) when is_binary(identifier) do
    if Config.settings!().workspace.cleanup_on_terminal do
      Workspace.remove_issue_workspaces(identifier, worker_host)
    else
      log_retained_terminal_workspace(identifier, %{worker_host: worker_host})
    end
  end

  defp cleanup_issue_workspace(_issue_or_identifier, _worker_host), do: :ok

  defp log_retained_terminal_workspace(issue_or_identifier, metadata) do
    context =
      case issue_or_identifier do
        %Issue{} = issue -> issue_context(issue)
        identifier -> "issue_identifier=#{identifier}"
      end

    Logger.info("Retaining terminal workspace for #{context} worker_host=#{worker_host_for_log(metadata[:worker_host])}; workspace.cleanup_on_terminal=false")
    :ok
  end

  defp run_terminal_workspace_cleanup do
    if Config.settings!().workspace.cleanup_on_terminal do
      do_run_terminal_workspace_cleanup()
    else
      Logger.info("Skipping startup terminal workspace cleanup because workspace.cleanup_on_terminal=false")
    end
  end

  defp do_run_terminal_workspace_cleanup do
    case Tracker.fetch_issues_by_states(Config.settings!().tracker.terminal_states) do
      {:ok, issues} ->
        issues
        |> Enum.each(fn
          %Issue{} = issue ->
            cleanup_issue_workspace(issue)

          _ ->
            :ok
        end)

      {:error, reason} ->
        Logger.warning("Skipping startup terminal workspace cleanup; failed to fetch terminal issues: #{inspect(reason)}")
    end
  end

  defp notify_dashboard do
    StatusDashboard.notify_update()
  end

  defp handle_active_retry(state, issue, attempt, metadata) do
    if retry_candidate_issue?(issue, terminal_state_set()) and
         dispatch_slots_available?(issue, state) and
         worker_slots_available?(state, metadata[:worker_host]) do
      case refresh_issue_for_dispatch(issue) do
        {:ok, %Issue{} = refreshed_issue} ->
          {:noreply,
           do_dispatch_issue(
             state,
             refreshed_issue,
             attempt,
             metadata[:worker_host],
             metadata[:coordination_prompt],
             metadata[:coordination_message_id],
             metadata[:coordination_action_id],
             false
           )}

        {:skip, :missing} ->
          {:noreply, release_issue_claim(state, issue.id)}

        {:skip, %Issue{} = refreshed_issue} ->
          handle_retry_issue_lookup(refreshed_issue, state, issue.id, attempt, metadata)

        {:error, reason} ->
          {:noreply,
           retry_failure(
             state,
             issue.id,
             attempt + 1,
             Map.merge(metadata, %{
               identifier: issue.identifier,
               error: "retry dispatch refresh failed: #{inspect(reason)}"
             }),
             %{issue: issue, identifier: issue.identifier, workspace_path: metadata[:workspace_path]}
           )}
      end
    else
      Logger.debug("No available slots for retrying #{issue_context(issue)}; retrying again")

      {:noreply,
       schedule_issue_retry(
         state,
         issue.id,
         attempt,
         Map.merge(metadata, %{
           identifier: issue.identifier,
           error: "no available orchestrator slots"
         })
       )}
    end
  end

  defp release_issue_claim(%State{} = state, issue_id) do
    _ = Workspace.clear_continuation_attempts(issue_id)
    _ = Workspace.clear_failure_attempts(issue_id)

    %{
      state
      | claimed: MapSet.delete(state.claimed, issue_id),
        blocked: Map.delete(state.blocked, issue_id),
        retry_attempts: Map.delete(state.retry_attempts, issue_id),
        continuation_attempts: Map.delete(state.continuation_attempts, issue_id)
    }
  end

  defp put_continuation_attempt(%State{} = state, issue_id, attempt)
       when is_binary(issue_id) and is_integer(attempt) do
    %{state | continuation_attempts: Map.put(state.continuation_attempts, issue_id, attempt)}
  end

  defp retry_delay(attempt, metadata) when is_integer(attempt) and attempt > 0 and is_map(metadata) do
    if metadata[:delay_type] == :continuation and attempt == 1 do
      @continuation_retry_delay_ms
    else
      failure_retry_delay(attempt)
    end
  end

  defp failure_retry_delay(attempt) do
    max_delay_power = min(attempt - 1, 10)
    min(@failure_retry_base_ms * (1 <<< max_delay_power), Config.settings!().agent.max_retry_backoff_ms)
  end

  defp normalize_retry_attempt(attempt) when is_integer(attempt) and attempt > 0, do: attempt
  defp normalize_retry_attempt(_attempt), do: 0

  defp next_retry_attempt_from_running(running_entry) do
    case Map.get(running_entry, :retry_attempt) do
      attempt when is_integer(attempt) and attempt > 0 -> attempt + 1
      _ -> nil
    end
  end

  defp pick_retry_identifier(issue_id, previous_retry, metadata) do
    metadata[:identifier] || Map.get(previous_retry, :identifier) || issue_id
  end

  defp pick_retry_issue_url(previous_retry, metadata) do
    metadata[:issue_url] || Map.get(previous_retry, :issue_url)
  end

  defp pick_retry_error(previous_retry, metadata) do
    metadata[:error] || Map.get(previous_retry, :error)
  end

  defp pick_retry_worker_host(previous_retry, metadata) do
    metadata[:worker_host] || Map.get(previous_retry, :worker_host)
  end

  defp pick_retry_workspace_path(previous_retry, metadata) do
    metadata[:workspace_path] || Map.get(previous_retry, :workspace_path)
  end

  defp pick_retry_session_id(previous_retry, metadata) do
    metadata[:session_id] || Map.get(previous_retry, :session_id)
  end

  defp maybe_put_runtime_value(running_entry, _key, nil), do: running_entry

  defp maybe_put_runtime_value(running_entry, key, value) when is_map(running_entry) do
    Map.put(running_entry, key, value)
  end

  defp select_worker_host(%State{} = state, preferred_worker_host) do
    case Config.settings!().worker.ssh_hosts do
      [] ->
        nil

      hosts ->
        available_hosts = Enum.filter(hosts, &worker_host_slots_available?(state, &1))

        cond do
          available_hosts == [] ->
            :no_worker_capacity

          preferred_worker_host_available?(preferred_worker_host, available_hosts) ->
            preferred_worker_host

          true ->
            least_loaded_worker_host(state, available_hosts)
        end
    end
  end

  defp preferred_worker_host_available?(preferred_worker_host, hosts)
       when is_binary(preferred_worker_host) and is_list(hosts) do
    preferred_worker_host != "" and preferred_worker_host in hosts
  end

  defp preferred_worker_host_available?(_preferred_worker_host, _hosts), do: false

  defp least_loaded_worker_host(%State{} = state, hosts) when is_list(hosts) do
    hosts
    |> Enum.with_index()
    |> Enum.min_by(fn {host, index} ->
      {running_worker_host_count(state.running, host), index}
    end)
    |> elem(0)
  end

  defp running_worker_host_count(running, worker_host) when is_map(running) and is_binary(worker_host) do
    Enum.count(running, fn
      {_issue_id, %{worker_host: ^worker_host}} -> true
      _ -> false
    end)
  end

  defp worker_slots_available?(%State{} = state) do
    select_worker_host(state, nil) != :no_worker_capacity
  end

  defp worker_slots_available?(%State{} = state, preferred_worker_host) do
    select_worker_host(state, preferred_worker_host) != :no_worker_capacity
  end

  defp worker_host_slots_available?(%State{} = state, worker_host) when is_binary(worker_host) do
    case Config.settings!().worker.max_concurrent_agents_per_host do
      limit when is_integer(limit) and limit > 0 ->
        running_worker_host_count(state.running, worker_host) < limit

      _ ->
        true
    end
  end

  defp find_issue_by_id(issues, issue_id) when is_binary(issue_id) do
    Enum.find(issues, fn
      %Issue{id: ^issue_id} ->
        true

      _ ->
        false
    end)
  end

  defp find_issue_id_for_ref(running, ref) do
    running
    |> Enum.find_value(fn {issue_id, %{ref: running_ref}} ->
      if running_ref == ref, do: issue_id
    end)
  end

  defp running_entry_session_id(%{session_id: session_id}) when is_binary(session_id),
    do: session_id

  defp running_entry_session_id(_running_entry), do: "n/a"

  defp persist_worker_agent_result(
         %{issue: %Issue{id: assignment_id}, execution_id: execution_id} = entry,
         worker_reason
       )
       when is_binary(assignment_id) and is_binary(execution_id) do
    coordination = Config.settings!().coordination

    if coordination.enabled or is_binary(Map.get(entry, :coordination_action_id)) or
         is_binary(Map.get(entry, :coordination_message_id)),
       do: persist_coordination_result(coordination.state_root, assignment_id, execution_id, entry, worker_reason),
       else: :ok
  end

  defp persist_worker_agent_result(_entry, _worker_reason), do: :ok

  defp persist_coordination_result(state_root, assignment_id, execution_id, entry, worker_reason) do
    record = build_agent_result_record(entry)

    with {:ok, _stored, _disposition} <-
           Store.record_agent_result(state_root, assignment_id, execution_id, record),
         :ok <- resolve_delegation_handoff(state_root, assignment_id, execution_id, entry, worker_reason),
         :ok <- complete_dispatched_coordination_actions(state_root, assignment_id, entry, worker_reason) do
      :ok
    else
      {:error, reason} ->
        Logger.error(
          "Failed to persist coordination result issue_id=#{assignment_id} " <>
            "execution_id=#{execution_id} reason=#{inspect(reason)}"
        )

        {:error, "unable to persist/reconcile coordination result: #{inspect(reason)}"}
    end
  end

  defp resolve_delegation_handoff(root, assignment_id, execution_id, entry, worker_reason) do
    message_id = Map.get(entry, :coordination_message_id)

    if is_nil(message_id) do
      :ok
    else
      resolve_delegated_message(root, assignment_id, execution_id, message_id, worker_reason)
    end
  end

  defp resolve_delegated_message(root, assignment_id, execution_id, message_id, worker_reason) do
    case worker_reason do
      :normal ->
        case Store.acknowledge_message(root, assignment_id, message_id, execution_id) do
          {:ok, _message, _disposition} -> :ok
          {:error, reason} -> {:error, {:delegation_acknowledgement_failed, reason}}
        end

      _ ->
        case Store.transition_message(root, assignment_id, message_id, "blocked") do
          {:ok, _message, _disposition} -> :ok
          {:error, reason} -> {:error, {:delegation_block_failed, reason}}
        end
    end
  end

  defp complete_dispatched_coordination_actions(root, assignment_id, entry, worker_reason) do
    case Map.get(entry, :coordination_message_id) do
      nil -> Store.complete_dispatched_actions(root, assignment_id)
      _message_id -> complete_delegated_coordination_action(root, assignment_id, entry, worker_reason)
    end
  end

  defp complete_delegated_coordination_action(root, assignment_id, entry, :normal) do
    Store.transition(root, assignment_id, entry.coordination_action_id, "completed", nil)
    |> case do
      {:ok, _action, _disposition} -> :ok
      {:error, reason} -> {:error, {:delegation_action_completion_failed, reason}}
    end
  end

  defp complete_delegated_coordination_action(root, assignment_id, entry, _worker_reason) do
    Store.transition(root, assignment_id, entry.coordination_action_id, "blocked", nil)
    |> case do
      {:ok, _action, _disposition} -> :ok
      {:error, reason} -> {:error, {:delegation_action_block_failed, reason}}
    end
  end

  defp build_agent_result_record(entry) do
    record =
      case Map.get(entry, :agent_result) do
        %{"status" => "valid", "result" => result} ->
          build_verified_agent_result_record(result, entry)

        %{"status" => "invalid_result"} ->
          %{"status" => "invalid_result", "result" => nil, "session_id" => Map.get(entry, :session_id)}

        _ ->
          %{"status" => "unstructured_result", "result" => nil, "session_id" => Map.get(entry, :session_id)}
      end

    Map.merge(record, token_usage_record(entry))
  end

  defp token_usage_record(entry) do
    total_tokens = Map.get(entry, :codex_total_tokens, 0)
    input_tokens = Map.get(entry, :codex_input_tokens, 0)
    output_tokens = Map.get(entry, :codex_output_tokens, 0)
    fallback_total = input_tokens + output_tokens
    token_total = if total_tokens > 0, do: total_tokens, else: fallback_total

    %{"token_total" => token_total, "token_usage_known" => token_total > 0}
  end

  defp build_verified_agent_result_record(result, entry) do
    verification =
      case result["candidate"] do
        %{} = candidate -> Candidate.verify(candidate, Map.get(entry, :workspace_path) || "")
        nil -> {:error, :candidate_missing}
      end

    case verification do
      {:ok, evidence} ->
        %{
          "status" => "agent_claim",
          "result" => result,
          "candidate_evidence" => evidence,
          "session_id" => Map.get(entry, :session_id)
        }

      {:error, reason} ->
        %{
          "status" => "agent_claim_unverified",
          "result" => result,
          "candidate_verification_error" => inspect(reason),
          "session_id" => Map.get(entry, :session_id)
        }
    end
  end

  defp new_execution_id do
    :crypto.strong_rand_bytes(16) |> Base.encode16(case: :lower)
  end

  defp issue_context(%Issue{id: issue_id, identifier: identifier}) do
    "issue_id=#{issue_id} issue_identifier=#{identifier}"
  end

  defp worker_host_for_log(nil), do: "local"
  defp worker_host_for_log(worker_host), do: worker_host

  defp available_slots(%State{} = state) do
    max(
      (state.max_concurrent_agents || Config.settings!().agent.max_concurrent_agents) -
        map_size(state.running),
      0
    )
  end

  @spec request_refresh() :: map() | :unavailable
  def request_refresh do
    request_refresh(__MODULE__)
  end

  @spec request_refresh(GenServer.server()) :: map() | :unavailable
  def request_refresh(server) do
    if Process.whereis(server) do
      GenServer.call(server, :request_refresh)
    else
      :unavailable
    end
  end

  @spec snapshot() :: map() | :timeout | :unavailable
  def snapshot, do: snapshot(__MODULE__, 15_000)

  @spec snapshot(GenServer.server(), timeout()) :: map() | :timeout | :unavailable
  def snapshot(server, timeout) do
    if Process.whereis(server) do
      try do
        GenServer.call(server, :snapshot, timeout)
      catch
        :exit, {:timeout, _} -> :timeout
        :exit, _ -> :unavailable
      end
    else
      :unavailable
    end
  end

  @impl true
  def handle_call(:snapshot, _from, state) do
    state = refresh_runtime_config(state)
    now = DateTime.utc_now()
    now_ms = System.monotonic_time(:millisecond)

    running =
      state.running
      |> Enum.map(fn {issue_id, metadata} ->
        %{
          issue_id: issue_id,
          identifier: metadata.identifier,
          issue_url: metadata.issue.url,
          state: metadata.issue.state,
          worker_host: Map.get(metadata, :worker_host),
          workspace_path: Map.get(metadata, :workspace_path),
          session_id: metadata.session_id,
          codex_app_server_pid: metadata.codex_app_server_pid,
          codex_input_tokens: metadata.codex_input_tokens,
          codex_output_tokens: metadata.codex_output_tokens,
          codex_total_tokens: metadata.codex_total_tokens,
          turn_count: Map.get(metadata, :turn_count, 0),
          started_at: metadata.started_at,
          last_codex_timestamp: metadata.last_codex_timestamp,
          last_codex_message: metadata.last_codex_message,
          last_codex_event: metadata.last_codex_event,
          recent_codex_logs: Map.get(metadata, :recent_codex_logs, []),
          runtime_seconds: running_seconds(metadata.started_at, now)
        }
      end)

    retrying =
      state.retry_attempts
      |> Enum.map(fn {issue_id, %{attempt: attempt, due_at_ms: due_at_ms} = retry} ->
        %{
          issue_id: issue_id,
          attempt: attempt,
          due_in_ms: max(0, due_at_ms - now_ms),
          identifier: Map.get(retry, :identifier),
          issue_url: Map.get(retry, :issue_url),
          error: Map.get(retry, :error),
          worker_host: Map.get(retry, :worker_host),
          workspace_path: Map.get(retry, :workspace_path)
        }
      end)

    blocked =
      state.blocked
      |> Enum.map(fn {issue_id, metadata} ->
        %{
          issue_id: issue_id,
          identifier: Map.get(metadata, :identifier),
          issue_url: blocked_issue_url(metadata),
          state: blocked_issue_state(metadata),
          worker_host: Map.get(metadata, :worker_host),
          workspace_path: Map.get(metadata, :workspace_path),
          session_id: Map.get(metadata, :session_id),
          error: Map.get(metadata, :error),
          blocked_at: Map.get(metadata, :blocked_at),
          last_codex_timestamp: Map.get(metadata, :last_codex_timestamp),
          last_codex_message: Map.get(metadata, :last_codex_message),
          last_codex_event: Map.get(metadata, :last_codex_event)
        }
      end)

    {:reply,
     %{
       running: running,
       retrying: retrying,
       blocked: blocked,
       codex_totals: state.codex_totals,
       rate_limits: Map.get(state, :codex_rate_limits),
       polling: %{
         checking?: state.poll_check_in_progress == true,
         next_poll_in_ms: next_poll_in_ms(state.next_poll_due_at_ms, now_ms),
         poll_interval_ms: state.poll_interval_ms
       }
     }, state}
  end

  def handle_call(:request_refresh, _from, state) do
    now_ms = System.monotonic_time(:millisecond)
    already_due? = is_integer(state.next_poll_due_at_ms) and state.next_poll_due_at_ms <= now_ms
    coalesced = state.poll_check_in_progress == true or already_due?
    state = if coalesced, do: state, else: schedule_tick(state, 0)

    {:reply,
     %{
       queued: true,
       coalesced: coalesced,
       requested_at: DateTime.utc_now(),
       operations: ["poll", "reconcile"]
     }, state}
  end

  defp blocked_issue_state(%{issue: %Issue{state: state}}), do: state
  defp blocked_issue_state(_metadata), do: nil

  defp blocked_issue_url(%{issue: %Issue{url: url}}), do: url
  defp blocked_issue_url(_metadata), do: nil

  defp integrate_codex_update(running_entry, %{event: event, timestamp: timestamp} = update) do
    token_delta = extract_token_delta(running_entry, update)
    codex_input_tokens = Map.get(running_entry, :codex_input_tokens, 0)
    codex_output_tokens = Map.get(running_entry, :codex_output_tokens, 0)
    codex_total_tokens = Map.get(running_entry, :codex_total_tokens, 0)
    codex_app_server_pid = Map.get(running_entry, :codex_app_server_pid)
    last_reported_input = Map.get(running_entry, :codex_last_reported_input_tokens, 0)
    last_reported_output = Map.get(running_entry, :codex_last_reported_output_tokens, 0)
    last_reported_total = Map.get(running_entry, :codex_last_reported_total_tokens, 0)
    turn_count = Map.get(running_entry, :turn_count, 0)
    agent_result = extract_agent_result(update, running_entry.issue)

    {
      Map.merge(running_entry, %{
        last_codex_timestamp: timestamp,
        last_codex_message: summarize_codex_update(update),
        recent_codex_logs: append_recent_codex_log(Map.get(running_entry, :recent_codex_logs, []), update),
        session_id: session_id_for_update(running_entry.session_id, update),
        last_codex_event: event,
        codex_app_server_pid: codex_app_server_pid_for_update(codex_app_server_pid, update),
        codex_input_tokens: codex_input_tokens + token_delta.input_tokens,
        codex_output_tokens: codex_output_tokens + token_delta.output_tokens,
        codex_total_tokens: codex_total_tokens + token_delta.total_tokens,
        codex_last_reported_input_tokens: max(last_reported_input, token_delta.input_reported),
        codex_last_reported_output_tokens: max(last_reported_output, token_delta.output_reported),
        codex_last_reported_total_tokens: max(last_reported_total, token_delta.total_reported),
        turn_count: turn_count_for_update(turn_count, running_entry.session_id, update),
        agent_result: agent_result || Map.get(running_entry, :agent_result)
      }),
      token_delta
    }
  end

  defp extract_agent_result(%{payload: payload, event: :notification}, %Issue{id: issue_id})
       when is_binary(issue_id) and is_map(payload) do
    role = Config.settings!().coordination.role

    case AgentResult.extract(payload, issue_id, [role]) do
      {:ok, result} -> %{"status" => "valid", "result" => result}
      {:error, :invalid_result} -> %{"status" => "invalid_result"}
      {:error, :unstructured_result} -> nil
    end
  end

  defp extract_agent_result(_update, _issue), do: nil

  defp codex_app_server_pid_for_update(_existing, %{codex_app_server_pid: pid})
       when is_binary(pid),
       do: pid

  defp codex_app_server_pid_for_update(_existing, %{codex_app_server_pid: pid})
       when is_integer(pid),
       do: Integer.to_string(pid)

  defp codex_app_server_pid_for_update(_existing, %{codex_app_server_pid: pid}) when is_list(pid),
    do: to_string(pid)

  defp codex_app_server_pid_for_update(existing, _update), do: existing

  defp session_id_for_update(_existing, %{session_id: session_id}) when is_binary(session_id),
    do: session_id

  defp session_id_for_update(existing, _update), do: existing

  defp turn_count_for_update(existing_count, existing_session_id, %{
         event: :session_started,
         session_id: session_id
       })
       when is_integer(existing_count) and is_binary(session_id) do
    if session_id == existing_session_id do
      existing_count
    else
      existing_count + 1
    end
  end

  defp turn_count_for_update(existing_count, _existing_session_id, _update)
       when is_integer(existing_count),
       do: existing_count

  defp turn_count_for_update(_existing_count, _existing_session_id, _update), do: 0

  defp summarize_codex_update(update) do
    %{
      event: update[:event],
      message: update[:payload] || update[:raw],
      timestamp: update[:timestamp]
    }
  end

  defp append_recent_codex_log(logs, %{event: :stream_log, message: message, timestamp: timestamp})
       when is_binary(message) do
    entry = %{at: timestamp, message: String.slice(message, 0, 500)}
    (logs ++ [entry]) |> Enum.take(-8)
  end

  defp append_recent_codex_log(logs, _update), do: logs

  defp schedule_tick(%State{} = state, delay_ms) when is_integer(delay_ms) and delay_ms >= 0 do
    if is_reference(state.tick_timer_ref) do
      Process.cancel_timer(state.tick_timer_ref)
    end

    tick_token = make_ref()
    timer_ref = Process.send_after(self(), {:tick, tick_token}, delay_ms)

    %{
      state
      | tick_timer_ref: timer_ref,
        tick_token: tick_token,
        next_poll_due_at_ms: System.monotonic_time(:millisecond) + delay_ms
    }
  end

  defp schedule_poll_cycle_start do
    :timer.send_after(@poll_transition_render_delay_ms, self(), :run_poll_cycle)
    :ok
  end

  defp next_poll_in_ms(nil, _now_ms), do: nil

  defp next_poll_in_ms(next_poll_due_at_ms, now_ms) when is_integer(next_poll_due_at_ms) do
    max(0, next_poll_due_at_ms - now_ms)
  end

  defp pop_running_entry(state, issue_id) do
    {Map.get(state.running, issue_id), %{state | running: Map.delete(state.running, issue_id)}}
  end

  defp record_session_completion_totals(state, running_entry) when is_map(running_entry) do
    runtime_seconds = running_seconds(running_entry.started_at, DateTime.utc_now())

    codex_totals =
      apply_token_delta(
        state.codex_totals,
        %{
          input_tokens: 0,
          output_tokens: 0,
          total_tokens: 0,
          seconds_running: runtime_seconds
        }
      )

    %{state | codex_totals: codex_totals}
  end

  defp record_session_completion_totals(state, _running_entry), do: state

  defp refresh_runtime_config(%State{} = state) do
    config = Config.settings!()

    %{
      state
      | poll_interval_ms: config.polling.interval_ms,
        max_concurrent_agents: config.agent.max_concurrent_agents
    }
  end

  defp retry_candidate_issue?(%Issue{} = issue, terminal_states) do
    candidate_issue?(issue, active_state_set(), terminal_states)
  end

  defp dispatch_slots_available?(%Issue{} = issue, %State{} = state) do
    available_slots(state) > 0 and state_slots_available?(issue, state.running)
  end

  defp apply_codex_token_delta(
         %{codex_totals: codex_totals} = state,
         %{input_tokens: input, output_tokens: output, total_tokens: total} = token_delta
       )
       when is_integer(input) and is_integer(output) and is_integer(total) do
    %{state | codex_totals: apply_token_delta(codex_totals, token_delta)}
  end

  defp apply_codex_token_delta(state, _token_delta), do: state

  defp apply_codex_rate_limits(%State{} = state, update) when is_map(update) do
    case extract_rate_limits(update) do
      %{} = rate_limits ->
        %{state | codex_rate_limits: rate_limits}

      _ ->
        state
    end
  end

  defp apply_codex_rate_limits(state, _update), do: state

  defp apply_token_delta(codex_totals, token_delta) do
    input_tokens = Map.get(codex_totals, :input_tokens, 0) + token_delta.input_tokens
    output_tokens = Map.get(codex_totals, :output_tokens, 0) + token_delta.output_tokens
    total_tokens = Map.get(codex_totals, :total_tokens, 0) + token_delta.total_tokens

    seconds_running =
      Map.get(codex_totals, :seconds_running, 0) + Map.get(token_delta, :seconds_running, 0)

    %{
      input_tokens: max(0, input_tokens),
      output_tokens: max(0, output_tokens),
      total_tokens: max(0, total_tokens),
      seconds_running: max(0, seconds_running)
    }
  end

  defp extract_token_delta(running_entry, %{event: _, timestamp: _} = update) do
    running_entry = running_entry || %{}
    usage = extract_token_usage(update)

    {
      compute_token_delta(
        running_entry,
        :input,
        usage,
        :codex_last_reported_input_tokens
      ),
      compute_token_delta(
        running_entry,
        :output,
        usage,
        :codex_last_reported_output_tokens
      ),
      compute_token_delta(
        running_entry,
        :total,
        usage,
        :codex_last_reported_total_tokens
      )
    }
    |> Tuple.to_list()
    |> then(fn [input, output, total] ->
      %{
        input_tokens: input.delta,
        output_tokens: output.delta,
        total_tokens: total.delta,
        input_reported: input.reported,
        output_reported: output.reported,
        total_reported: total.reported
      }
    end)
  end

  defp compute_token_delta(running_entry, token_key, usage, reported_key) do
    next_total = get_token_usage(usage, token_key)
    prev_reported = Map.get(running_entry, reported_key, 0)

    delta =
      if is_integer(next_total) and next_total >= prev_reported do
        next_total - prev_reported
      else
        0
      end

    %{
      delta: max(delta, 0),
      reported: if(is_integer(next_total), do: next_total, else: prev_reported)
    }
  end

  defp extract_token_usage(update) do
    payloads = [
      update[:usage],
      Map.get(update, "usage"),
      Map.get(update, :usage),
      update[:payload],
      Map.get(update, "payload"),
      update
    ]

    Enum.find_value(payloads, &absolute_token_usage_from_payload/1) ||
      Enum.find_value(payloads, &turn_completed_usage_from_payload/1) ||
      %{}
  end

  defp extract_rate_limits(update) do
    rate_limits_from_payload(update[:rate_limits]) ||
      rate_limits_from_payload(Map.get(update, "rate_limits")) ||
      rate_limits_from_payload(Map.get(update, :rate_limits)) ||
      rate_limits_from_payload(update[:payload]) ||
      rate_limits_from_payload(Map.get(update, "payload")) ||
      rate_limits_from_payload(update)
  end

  defp absolute_token_usage_from_payload(payload) when is_map(payload) do
    absolute_paths = [
      ["params", "msg", "payload", "info", "total_token_usage"],
      [:params, :msg, :payload, :info, :total_token_usage],
      ["params", "msg", "info", "total_token_usage"],
      [:params, :msg, :info, :total_token_usage],
      ["params", "tokenUsage", "total"],
      [:params, :tokenUsage, :total],
      ["tokenUsage", "total"],
      [:tokenUsage, :total]
    ]

    explicit_map_at_paths(payload, absolute_paths)
  end

  defp absolute_token_usage_from_payload(_payload), do: nil

  defp turn_completed_usage_from_payload(payload) when is_map(payload) do
    method = Map.get(payload, "method") || Map.get(payload, :method)

    if method in ["turn/completed", :turn_completed] do
      direct =
        Map.get(payload, "usage") ||
          Map.get(payload, :usage) ||
          map_at_path(payload, ["params", "usage"]) ||
          map_at_path(payload, [:params, :usage])

      if is_map(direct) and integer_token_map?(direct), do: direct
    end
  end

  defp turn_completed_usage_from_payload(_payload), do: nil

  defp rate_limits_from_payload(payload) when is_map(payload) do
    direct = Map.get(payload, "rate_limits") || Map.get(payload, :rate_limits)

    cond do
      rate_limits_map?(direct) ->
        direct

      rate_limits_map?(payload) ->
        payload

      true ->
        rate_limit_payloads(payload)
    end
  end

  defp rate_limits_from_payload(payload) when is_list(payload) do
    rate_limit_payloads(payload)
  end

  defp rate_limits_from_payload(_payload), do: nil

  defp rate_limit_payloads(payload) when is_map(payload) do
    Map.values(payload)
    |> Enum.reduce_while(nil, fn
      value, nil ->
        case rate_limits_from_payload(value) do
          nil -> {:cont, nil}
          rate_limits -> {:halt, rate_limits}
        end

      _value, result ->
        {:halt, result}
    end)
  end

  defp rate_limit_payloads(payload) when is_list(payload) do
    payload
    |> Enum.reduce_while(nil, fn
      value, nil ->
        case rate_limits_from_payload(value) do
          nil -> {:cont, nil}
          rate_limits -> {:halt, rate_limits}
        end

      _value, result ->
        {:halt, result}
    end)
  end

  defp rate_limits_map?(payload) when is_map(payload) do
    limit_id =
      Map.get(payload, "limit_id") ||
        Map.get(payload, :limit_id) ||
        Map.get(payload, "limit_name") ||
        Map.get(payload, :limit_name)

    has_buckets =
      Enum.any?(
        ["primary", :primary, "secondary", :secondary, "credits", :credits],
        &Map.has_key?(payload, &1)
      )

    !is_nil(limit_id) and has_buckets
  end

  defp rate_limits_map?(_payload), do: false

  defp explicit_map_at_paths(payload, paths) when is_map(payload) and is_list(paths) do
    Enum.find_value(paths, fn path ->
      value = map_at_path(payload, path)

      if is_map(value) and integer_token_map?(value), do: value
    end)
  end

  defp explicit_map_at_paths(_payload, _paths), do: nil

  defp map_at_path(payload, path) when is_map(payload) and is_list(path) do
    Enum.reduce_while(path, payload, fn key, acc ->
      if is_map(acc) and Map.has_key?(acc, key) do
        {:cont, Map.get(acc, key)}
      else
        {:halt, nil}
      end
    end)
  end

  defp map_at_path(_payload, _path), do: nil

  defp integer_token_map?(payload) do
    token_fields = [
      :input_tokens,
      :output_tokens,
      :total_tokens,
      :prompt_tokens,
      :completion_tokens,
      :inputTokens,
      :outputTokens,
      :totalTokens,
      :promptTokens,
      :completionTokens,
      "input_tokens",
      "output_tokens",
      "total_tokens",
      "prompt_tokens",
      "completion_tokens",
      "inputTokens",
      "outputTokens",
      "totalTokens",
      "promptTokens",
      "completionTokens"
    ]

    token_fields
    |> Enum.any?(fn field ->
      value = payload_get(payload, field)
      !is_nil(integer_like(value))
    end)
  end

  defp get_token_usage(usage, :input),
    do:
      payload_get(usage, [
        "input_tokens",
        "prompt_tokens",
        :input_tokens,
        :prompt_tokens,
        :input,
        "promptTokens",
        :promptTokens,
        "inputTokens",
        :inputTokens
      ])

  defp get_token_usage(usage, :output),
    do:
      payload_get(usage, [
        "output_tokens",
        "completion_tokens",
        :output_tokens,
        :completion_tokens,
        :output,
        :completion,
        "outputTokens",
        :outputTokens,
        "completionTokens",
        :completionTokens
      ])

  defp get_token_usage(usage, :total),
    do:
      payload_get(usage, [
        "total_tokens",
        "total",
        :total_tokens,
        :total,
        "totalTokens",
        :totalTokens
      ])

  defp payload_get(payload, fields) when is_list(fields) do
    Enum.find_value(fields, fn field -> map_integer_value(payload, field) end)
  end

  defp payload_get(payload, field), do: map_integer_value(payload, field)

  defp map_integer_value(payload, field) do
    if is_map(payload) do
      value = Map.get(payload, field)
      integer_like(value)
    else
      nil
    end
  end

  defp running_seconds(%DateTime{} = started_at, %DateTime{} = now) do
    max(0, DateTime.diff(now, started_at, :second))
  end

  defp running_seconds(_started_at, _now), do: 0

  defp integer_like(value) when is_integer(value) and value >= 0, do: value

  defp integer_like(value) when is_binary(value) do
    case Integer.parse(String.trim(value)) do
      {num, _} when num >= 0 -> num
      _ -> nil
    end
  end

  defp integer_like(_value), do: nil
end
