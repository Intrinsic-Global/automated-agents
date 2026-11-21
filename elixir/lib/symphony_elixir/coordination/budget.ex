defmodule SymphonyElixir.Coordination.Budget do
  @moduledoc "Calculates which coordinator actions remain within assignment budgets."

  @spec allowed_actions([map()], [map()], map()) :: {:ok, [String.t()]} | {:error, atom()}
  def allowed_actions(results, actions, settings)
      when is_list(results) and is_list(actions) and is_map(settings) do
    with :ok <- validate_inputs(results, actions, settings),
         :ok <- validate_progress(results, settings),
         :ok <- validate_active_age(results, settings) do
      enabled_actions = Map.fetch!(settings, :enabled_actions)
      action_set = MapSet.new(enabled_actions)
      action_set = limit_agent_executions(action_set, results, Map.fetch!(settings, :max_agent_executions))
      action_set = limit_review_cycles(action_set, actions, Map.fetch!(settings, :max_review_cycles))
      action_set = limit_delegation_depth(action_set, actions, Map.fetch!(settings, :max_delegation_depth))

      with {:ok, action_set} <- limit_assignment_tokens(action_set, results, settings) do
        {:ok, Enum.filter(enabled_actions, &MapSet.member?(action_set, &1))}
      end
    end
  end

  def allowed_actions(_results, _actions, _settings), do: {:error, :invalid_budget_state}

  defp validate_inputs(results, actions, settings) do
    if valid_settings?(settings) and Enum.all?(results, &is_map/1) and Enum.all?(actions, &is_map/1),
      do: :ok,
      else: {:error, :invalid_budget_state}
  end

  defp valid_settings?(settings) do
    valid_actions?(Map.get(settings, :enabled_actions)) and
      positive_integer?(Map.get(settings, :max_agent_executions)) and
      positive_integer?(Map.get(settings, :max_consecutive_no_progress)) and
      positive_integer?(Map.get(settings, :max_review_cycles)) and
      non_negative_integer?(Map.get(settings, :max_delegation_depth)) and
      non_negative_integer?(Map.get(settings, :max_total_tokens_per_assignment)) and
      positive_integer?(Map.get(settings, :max_active_age_ms))
  end

  defp valid_actions?(actions) when is_list(actions), do: Enum.all?(actions, &is_binary/1)
  defp valid_actions?(_actions), do: false

  defp positive_integer?(value), do: is_integer(value) and value > 0
  defp non_negative_integer?(value), do: is_integer(value) and value >= 0

  defp validate_progress([], _settings), do: :ok

  defp validate_progress([latest | older], settings) do
    signature = progress_signature(latest)

    if is_nil(signature) do
      :ok
    else
      no_progress = Enum.take_while(older, &(progress_signature(&1) == signature)) |> length()

      if no_progress >= Map.fetch!(settings, :max_consecutive_no_progress),
        do: {:error, :no_progress_budget_exhausted},
        else: :ok
    end
  end

  defp validate_active_age([], _settings), do: :ok

  defp validate_active_age(results, settings) do
    oldest = List.last(results)
    now = Map.get(settings, :now, DateTime.utc_now())

    with %DateTime{} <- now,
         recorded_at when is_binary(recorded_at) <- Map.get(oldest, "recorded_at"),
         {:ok, started_at, _offset} <- DateTime.from_iso8601(recorded_at) do
      if DateTime.diff(now, started_at, :millisecond) >= Map.fetch!(settings, :max_active_age_ms),
        do: {:error, :active_age_budget_exhausted},
        else: :ok
    else
      nil -> {:error, :invalid_budget_state}
      _ -> {:error, :invalid_budget_state}
    end
  end

  defp progress_signature(%{
         "result" => %{
           "status" => "agent_claim",
           "candidate_evidence" => %{"tree" => tree},
           "result" => %{}
         }
       })
       when is_binary(tree),
       do: {"verified", tree}

  defp progress_signature(%{"result" => %{"status" => "agent_claim", "result" => result}})
       when is_map(result),
       do: {"no_candidate", nil}

  defp progress_signature(%{"result" => %{"status" => "agent_claim_unverified", "result" => result}})
       when is_map(result),
       do: {"unverified", nil}

  defp progress_signature(_), do: nil

  defp limit_agent_executions(actions, results, max_executions) do
    if length(results) >= max_executions,
      do: MapSet.delete(actions, "continue"),
      else: actions
  end

  defp limit_review_cycles(actions, history, max_cycles) do
    cycles = Enum.count(history, &(get_in(&1, ["decision", "action"]) == "request_review"))

    if cycles >= max_cycles,
      do: MapSet.delete(actions, "request_review"),
      else: actions
  end

  defp limit_delegation_depth(actions, history, max_depth) do
    depth = Enum.count(history, &(get_in(&1, ["decision", "action"]) in ["delegate", "reconcile"]))

    if depth >= max_depth,
      do: actions |> MapSet.delete("delegate") |> MapSet.delete("reconcile"),
      else: actions
  end

  defp limit_assignment_tokens(actions, _results, %{max_total_tokens_per_assignment: 0}), do: {:ok, actions}

  defp limit_assignment_tokens(actions, results, settings) do
    max_tokens = Map.fetch!(settings, :max_total_tokens_per_assignment)

    if Enum.all?(results, &known_token_usage?/1) do
      total_tokens = Enum.reduce(results, 0, &(Map.fetch!(&1, "token_total") + &2))

      if total_tokens >= max_tokens,
        do: {:ok, actions |> MapSet.delete("continue") |> MapSet.delete("delegate") |> MapSet.delete("reconcile")},
        else: {:ok, actions}
    else
      {:error, :token_usage_unavailable}
    end
  end

  defp known_token_usage?(%{"token_usage_known" => true, "token_total" => total_tokens})
       when is_integer(total_tokens) and total_tokens >= 0,
       do: true

  defp known_token_usage?(_result), do: false
end
