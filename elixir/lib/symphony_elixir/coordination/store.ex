defmodule SymphonyElixir.Coordination.Store do
  @moduledoc "Durable, idempotent storage for host-authorized coordination actions."

  alias SymphonyElixir.Coordination.Context

  @schema "symphony.coordination-actions.v1"
  @statuses ["intent", "dispatched", "uncertain", "completed", "blocked"]
  @planner_attempt_outcomes ["authorized", "failed"]
  @planner_metadata_fields [
    "context_digest",
    "planner_config_digest",
    "decision_digest",
    "token_total",
    "duration_ms",
    "failure_code"
  ]
  @pending_statuses ["intent", "dispatched", "uncertain"]
  @message_types [
    "task_request",
    "finding",
    "clarification_request",
    "evidence_request",
    "candidate_ready",
    "review_result",
    "blocker",
    "completion_report"
  ]
  @message_statuses ["queued", "delivered", "acknowledged", "blocked"]
  @message_transitions %{
    "queued" => ["delivered", "blocked"],
    "delivered" => ["acknowledged", "blocked"],
    "acknowledged" => [],
    "blocked" => []
  }
  @message_input_fields [
    "message_id",
    "assignment_id",
    "sender_execution_id",
    "recipient_role",
    "recipient_assignment_id",
    "type",
    "payload",
    "evidence_refs",
    "policy_version"
  ]
  @message_record_fields @message_input_fields ++
                           [
                             "payload_digest",
                             "status",
                             "created_at",
                             "delivered_by",
                             "delivered_at",
                             "acknowledged_at",
                             "blocked_at"
                           ]
  @transitions %{
    "intent" => ["dispatched", "uncertain", "completed", "blocked"],
    "dispatched" => ["uncertain", "completed", "blocked"],
    "uncertain" => ["completed", "blocked"],
    "completed" => [],
    "blocked" => []
  }

  @spec prepare_action(Path.t(), String.t(), String.t(), map()) ::
          {:ok, map(), :created | :existing} | {:error, atom() | term()}
  def prepare_action(root, assignment_id, request_id, decision),
    do: prepare_action(root, assignment_id, request_id, decision, nil)

  @spec prepare_action(Path.t(), String.t(), String.t(), map(), map() | nil) ::
          {:ok, map(), :created | :existing} | {:error, atom() | term()}
  def prepare_action(root, assignment_id, request_id, decision, planner_metadata)
      when is_binary(root) and is_binary(assignment_id) and is_binary(request_id) and is_map(decision),
      do: prepare_action(root, assignment_id, request_id, decision, planner_metadata, nil)

  def prepare_action(_root, _assignment_id, _request_id, _decision, _planner_metadata),
    do: {:error, :invalid_action}

  @spec prepare_action(Path.t(), String.t(), String.t(), map(), map() | nil, map() | nil) ::
          {:ok, map(), :created | :existing} | {:error, atom() | term()}
  def prepare_action(root, assignment_id, request_id, decision, planner_metadata, context_result)
      when is_binary(root) and is_binary(assignment_id) and is_binary(request_id) and is_map(decision) do
    with true <- String.valid?(assignment_id) and String.valid?(request_id),
         true <- String.trim(assignment_id) != "" and String.trim(request_id) != "",
         :ok <- validate_context_result(context_result, assignment_id, decision),
         {:ok, canonical} <- encode_payload(decision),
         {:ok, directory} <- ensure_root(root),
         {:ok, planner_attempt} <- build_planner_attempt(assignment_id, request_id, planner_metadata, "authorized") do
      payload_digest = sha256(canonical)
      record = action_record(assignment_id, request_id, payload_digest, decision, planner_attempt, context_result)
      action_path = action_path(directory, assignment_id)

      with_lock(action_path, fn -> prepare_action_locked(directory, action_path, assignment_id, request_id, record) end)
    else
      false -> {:error, :invalid_action}
      {:error, reason} -> {:error, reason}
    end
  rescue
    error -> {:error, {:store_failure, error.__struct__}}
  end

  def prepare_action(_root, _assignment_id, _request_id, _decision, _planner_metadata, _context_result),
    do: {:error, :invalid_action}

  defp validate_context_result(nil, _assignment_id, _decision), do: :ok

  defp validate_context_result(%{"context" => %{"assignment_id" => assignment_id}, "context_digest" => digest} = result, assignment_id, decision) do
    with :ok <- Context.verify(result),
         true <- decision["context_digest"] == digest do
      :ok
    else
      false -> {:error, :invalid_context}
      {:error, reason} -> {:error, reason}
    end
  end

  defp validate_context_result(_context_result, _assignment_id, _decision), do: {:error, :invalid_context}

  defp prepare_action_locked(directory, action_path, assignment_id, request_id, record) do
    with :ok <- ensure_failed_attempt_absent(directory, assignment_id, request_id) do
      update_action_file(action_path, assignment_id, record)
    end
  end

  @spec record_planner_attempt(Path.t(), String.t(), String.t(), map()) ::
          {:ok, map(), :created | :existing} | {:error, atom() | term()}
  def record_planner_attempt(root, assignment_id, attempt_id, metadata)
      when is_binary(root) and is_binary(assignment_id) and is_binary(attempt_id) and is_map(metadata) do
    with true <- valid_message_text?(assignment_id, 256),
         true <- valid_message_text?(attempt_id, 128),
         {:ok, record} <- build_planner_attempt(assignment_id, attempt_id, metadata, "failed"),
         {:ok, directory} <- ensure_root(root) do
      path = planner_attempt_path(directory, assignment_id)

      with_lock(path, fn -> record_planner_attempt_locked(path, assignment_id, record) end)
    else
      false -> {:error, :invalid_planner_attempt}
      {:error, reason} -> {:error, reason}
    end
  rescue
    error -> {:error, {:store_failure, error.__struct__}}
  end

  def record_planner_attempt(_root, _assignment_id, _attempt_id, _metadata),
    do: {:error, :invalid_planner_attempt}

  @spec list_planner_attempts(Path.t(), String.t()) :: {:ok, [map()]} | {:error, atom() | term()}
  def list_planner_attempts(root, assignment_id) when is_binary(root) and is_binary(assignment_id) do
    with {:ok, directory} <- existing_root(root) do
      list_planner_attempts_in_directory(directory, assignment_id)
    end
  rescue
    error -> {:error, {:store_failure, error.__struct__}}
  end

  def list_planner_attempts(_root, _assignment_id), do: {:error, :invalid_planner_attempt}

  defp list_planner_attempts_in_directory(nil, _assignment_id), do: {:ok, []}

  defp list_planner_attempts_in_directory(directory, assignment_id) do
    with {:ok, failed_attempts} <- read_planner_attempts_or_empty(directory, assignment_id),
         {:ok, actions} <- read_actions(directory, assignment_id),
         {:ok, attempts} <- merge_planner_attempts(failed_attempts ++ embedded_attempts(actions)) do
      {:ok, Enum.sort_by(attempts, & &1["recorded_at"], :desc)}
    end
  end

  defp embedded_attempts(actions), do: Enum.flat_map(actions, &List.wrap(&1["planner_attempt"]))

  defp read_planner_attempts_or_empty(directory, assignment_id) do
    case read_planner_attempt_file(planner_attempt_path(directory, assignment_id), assignment_id) do
      {:ok, attempts} -> {:ok, attempts}
      {:error, :enoent} -> {:ok, []}
      {:error, reason} -> {:error, reason}
    end
  end

  @spec list_actions(Path.t(), String.t()) :: {:ok, [map()]} | {:error, atom() | term()}
  def list_actions(root, assignment_id) when is_binary(root) and is_binary(assignment_id) do
    with {:ok, directory} <- existing_root(root) do
      read_actions(directory, assignment_id)
    end
  rescue
    error -> {:error, {:store_failure, error.__struct__}}
  end

  def list_actions(_root, _assignment_id), do: {:error, :invalid_action}

  @spec record_context(Path.t(), String.t(), String.t(), map()) ::
          {:ok, map(), :created | :existing} | {:error, atom() | term()}
  def record_context(root, assignment_id, request_id, context_result)
      when is_binary(root) and is_binary(assignment_id) and is_binary(request_id) and is_map(context_result) do
    with true <- valid_message_text?(assignment_id, 256),
         true <- valid_message_text?(request_id, 128),
         :ok <- validate_context_result(context_result, assignment_id, %{"context_digest" => context_result["context_digest"]}),
         {:ok, directory} <- ensure_root(root) do
      context = context_result["context"]
      digest = context_result["context_digest"]

      record = %{
        "request_id" => request_id,
        "assignment_id" => assignment_id,
        "context_digest" => digest,
        "context" => context,
        "payload_digest" => context_record_digest(digest, context),
        "recorded_at" => DateTime.utc_now() |> DateTime.to_iso8601()
      }

      path = context_path(directory, assignment_id)
      with_lock(path, fn -> record_context_locked(path, assignment_id, record) end)
    else
      false -> {:error, :invalid_context}
      {:error, reason} -> {:error, reason}
    end
  rescue
    error -> {:error, {:store_failure, error.__struct__}}
  end

  def record_context(_root, _assignment_id, _request_id, _context_result), do: {:error, :invalid_context}

  @spec list_contexts(Path.t(), String.t()) :: {:ok, [map()]} | {:error, atom() | term()}
  def list_contexts(root, assignment_id) when is_binary(root) and is_binary(assignment_id) do
    with {:ok, directory} <- existing_root(root), do: read_contexts_or_empty(directory, assignment_id)
  rescue
    error -> {:error, {:store_failure, error.__struct__}}
  end

  def list_contexts(_root, _assignment_id), do: {:error, :invalid_context}

  defp read_contexts_or_empty(nil, _assignment_id), do: {:ok, []}

  defp read_contexts_or_empty(directory, assignment_id) do
    case read_context_file(context_path(directory, assignment_id), assignment_id) do
      {:error, :enoent} -> {:ok, []}
      result -> result
    end
  end

  defp read_actions(nil, _assignment_id), do: {:ok, []}

  defp read_actions(directory, assignment_id) do
    case read_action_file(action_path(directory, assignment_id), assignment_id) do
      {:ok, actions} -> {:ok, actions}
      {:error, :enoent} -> {:ok, []}
      {:error, reason} -> {:error, reason}
    end
  end

  @spec recoverable_action(Path.t(), String.t()) ::
          {:ok, map() | nil} | {:error, atom() | term()}
  def recoverable_action(root, assignment_id) when is_binary(root) and is_binary(assignment_id) do
    with {:ok, actions} <- list_actions(root, assignment_id) do
      {:ok, Enum.find(actions, &(&1["status"] in ["intent", "dispatched", "uncertain"]))}
    end
  end

  def recoverable_action(_root, _assignment_id), do: {:error, :invalid_action}

  @spec complete_dispatched_actions(Path.t(), String.t()) :: :ok | {:error, term()}
  def complete_dispatched_actions(root, assignment_id) when is_binary(root) and is_binary(assignment_id) do
    with {:ok, actions} <- list_actions(root, assignment_id) do
      Enum.reduce_while(actions, :ok, &complete_action(root, assignment_id, &1, &2))
    end
  end

  def complete_dispatched_actions(_root, _assignment_id), do: {:error, :invalid_action}

  defp complete_action(
         root,
         assignment_id,
         %{"status" => "dispatched", "request_id" => request_id, "execution_id" => execution_id},
         :ok
       ) do
    case transition(root, assignment_id, request_id, "completed", execution_id) do
      {:ok, _record, _disposition} -> {:cont, :ok}
      {:error, reason} -> {:halt, {:error, reason}}
    end
  end

  defp complete_action(_root, _assignment_id, _action, :ok), do: {:cont, :ok}

  @spec record_agent_result(Path.t(), String.t(), String.t(), map()) ::
          {:ok, map(), :created | :existing} | {:error, atom() | term()}
  def record_agent_result(root, assignment_id, execution_id, result)
      when is_binary(root) and is_binary(assignment_id) and is_binary(execution_id) and is_map(result) do
    with true <- assignment_id != "" and execution_id != "",
         {:ok, canonical} <- encode_payload(result),
         {:ok, directory} <- ensure_root(root) do
      record = %{
        "execution_id" => execution_id,
        "payload_digest" => sha256(canonical),
        "result" => result,
        "recorded_at" => DateTime.utc_now() |> DateTime.to_iso8601()
      }

      path = result_path(directory, assignment_id)

      with_lock(path, fn -> record_result_locked(path, assignment_id, execution_id, record) end)
    else
      false -> {:error, :invalid_action}
      {:error, reason} -> {:error, reason}
    end
  rescue
    error -> {:error, {:store_failure, error.__struct__}}
  catch
    {:store_error, reason} -> {:error, reason}
  end

  def record_agent_result(_root, _assignment_id, _execution_id, _result),
    do: {:error, :invalid_action}

  @spec list_agent_results(Path.t(), String.t()) :: {:ok, [map()]} | {:error, atom() | term()}
  def list_agent_results(root, assignment_id) when is_binary(root) and is_binary(assignment_id) do
    with {:ok, directory} <- ensure_root(root) do
      path = result_path(directory, assignment_id)

      case read_result_file(path, assignment_id) do
        {:ok, results} -> {:ok, results}
        {:error, :enoent} -> {:ok, []}
        {:error, reason} -> {:error, reason}
      end
    end
  rescue
    error -> {:error, {:store_failure, error.__struct__}}
  end

  def list_agent_results(_root, _assignment_id), do: {:error, :invalid_action}

  @spec record_message(Path.t(), String.t(), map()) ::
          {:ok, map(), :created | :existing} | {:error, atom() | term()}
  def record_message(root, assignment_id, message)
      when is_binary(root) and is_binary(assignment_id) and is_map(message) do
    with :ok <- validate_message_input(assignment_id, message),
         {:ok, canonical} <- encode_payload(message),
         true <- byte_size(canonical) <= 16_384,
         {:ok, directory} <- ensure_root(root) do
      payload_digest = sha256(canonical)

      record = %{
        "message_id" => message["message_id"],
        "assignment_id" => assignment_id,
        "sender_execution_id" => message["sender_execution_id"],
        "recipient_role" => message["recipient_role"],
        "recipient_assignment_id" => message["recipient_assignment_id"],
        "type" => message["type"],
        "payload" => message["payload"],
        "evidence_refs" => message["evidence_refs"],
        "policy_version" => message["policy_version"],
        "payload_digest" => payload_digest,
        "status" => "queued",
        "created_at" => DateTime.utc_now() |> DateTime.to_iso8601(),
        "delivered_by" => nil,
        "delivered_at" => nil,
        "acknowledged_at" => nil,
        "blocked_at" => nil
      }

      path = message_path(directory, assignment_id)
      with_lock(path, fn -> record_message_locked(path, assignment_id, record) end)
    else
      false -> {:error, :invalid_message}
      {:error, reason} -> {:error, reason}
    end
  rescue
    error -> {:error, {:store_failure, error.__struct__}}
  end

  def record_message(_root, _assignment_id, _message), do: {:error, :invalid_message}

  @spec list_messages(Path.t(), String.t()) :: {:ok, [map()]} | {:error, atom() | term()}
  def list_messages(root, assignment_id) when is_binary(root) and is_binary(assignment_id) do
    with {:ok, directory} <- ensure_root(root) do
      case read_message_file(message_path(directory, assignment_id), assignment_id) do
        {:ok, messages} -> {:ok, messages}
        {:error, :enoent} -> {:ok, []}
        {:error, reason} -> {:error, reason}
      end
    end
  rescue
    error -> {:error, {:store_failure, error.__struct__}}
  end

  def list_messages(_root, _assignment_id), do: {:error, :invalid_message}

  @spec claim_message(Path.t(), String.t(), String.t(), String.t(), String.t()) ::
          {:ok, map(), :claimed | :existing} | {:error, atom() | term()}
  def claim_message(root, assignment_id, message_id, recipient_role, execution_id)
      when is_binary(root) and is_binary(assignment_id) and is_binary(message_id) and
             is_binary(recipient_role) and is_binary(execution_id) do
    with true <- valid_message_text?(message_id, 128),
         true <- valid_message_text?(recipient_role, 128),
         true <- valid_message_text?(execution_id, 128),
         {:ok, directory} <- ensure_root(root) do
      path = message_path(directory, assignment_id)

      with_lock(path, fn ->
        claim_message_locked(path, assignment_id, message_id, recipient_role, execution_id)
      end)
    else
      false -> {:error, :invalid_message_claim}
      {:error, reason} -> {:error, reason}
    end
  rescue
    _error -> {:error, :invalid_message_claim}
  end

  def claim_message(_root, _assignment_id, _message_id, _recipient_role, _execution_id),
    do: {:error, :invalid_message_claim}

  @spec acknowledge_message(Path.t(), String.t(), String.t(), String.t()) ::
          {:ok, map(), :updated | :existing} | {:error, atom() | term()}
  def acknowledge_message(root, assignment_id, message_id, execution_id)
      when is_binary(root) and is_binary(assignment_id) and is_binary(message_id) and is_binary(execution_id) do
    with true <- valid_message_text?(message_id, 128) and valid_message_text?(execution_id, 128),
         {:ok, directory} <- ensure_root(root) do
      path = message_path(directory, assignment_id)

      with_lock(path, fn ->
        acknowledge_message_locked(path, assignment_id, message_id, execution_id)
      end)
    else
      false -> {:error, :invalid_message_acknowledgement}
      {:error, reason} -> {:error, reason}
    end
  rescue
    _error -> {:error, :invalid_message_acknowledgement}
  end

  def acknowledge_message(_root, _assignment_id, _message_id, _execution_id),
    do: {:error, :invalid_message_acknowledgement}

  @spec transition_message(Path.t(), String.t(), String.t(), String.t()) ::
          {:ok, map(), :updated | :existing} | {:error, atom() | term()}
  def transition_message(root, assignment_id, message_id, status)
      when is_binary(root) and is_binary(assignment_id) and is_binary(message_id) and is_binary(status) do
    with true <- status == "blocked",
         {:ok, directory} <- ensure_root(root) do
      path = message_path(directory, assignment_id)

      with_lock(path, fn ->
        transition_message_locked(path, assignment_id, message_id, status)
      end)
    else
      false -> {:error, :invalid_message_transition}
      {:error, reason} -> {:error, reason}
    end
  rescue
    _error -> {:error, :invalid_message_transition}
  end

  def transition_message(_root, _assignment_id, _message_id, _status),
    do: {:error, :invalid_message_transition}

  @spec transition(Path.t(), String.t(), String.t(), String.t(), String.t() | nil) ::
          {:ok, map(), :updated | :existing} | {:error, atom() | term()}
  def transition(root, assignment_id, request_id, status, execution_id)
      when is_binary(root) and is_binary(assignment_id) and is_binary(request_id) and is_binary(status) do
    with true <- status in @statuses,
         true <- is_nil(execution_id) or (is_binary(execution_id) and String.trim(execution_id) != ""),
         {:ok, directory} <- ensure_root(root) do
      path = action_path(directory, assignment_id)

      with_lock(path, fn ->
        transition_action(path, assignment_id, request_id, status, execution_id)
      end)
    else
      false -> {:error, :invalid_transition}
      {:error, reason} -> {:error, reason}
    end
  rescue
    _error -> {:error, :invalid_transition}
  end

  def transition(_root, _assignment_id, _request_id, _status, _execution_id),
    do: {:error, :invalid_transition}

  @spec reconcile_uncertain_action(Path.t(), String.t(), String.t(), String.t(), String.t(), String.t()) ::
          {:ok, map()} | {:error, atom() | term()}
  def reconcile_uncertain_action(root, assignment_id, request_id, actor, reason, evidence_ref)
      when is_binary(root) and is_binary(assignment_id) and is_binary(request_id) and is_binary(actor) and
             is_binary(reason) and is_binary(evidence_ref) do
    with true <- valid_message_text?(actor, 128),
         true <- valid_message_text?(reason, 2_048),
         true <- valid_message_text?(evidence_ref, 1_024),
         {:ok, directory} <- ensure_root(root) do
      path = action_path(directory, assignment_id)

      with_lock(path, fn ->
        reconcile_uncertain_action_locked(path, assignment_id, request_id, actor, reason, evidence_ref)
      end)
    else
      false -> {:error, :invalid_reconciliation}
      {:error, reason} -> {:error, reason}
    end
  rescue
    error -> {:error, {:store_failure, error.__struct__}}
  end

  def reconcile_uncertain_action(_root, _assignment_id, _request_id, _actor, _reason, _evidence_ref),
    do: {:error, :invalid_reconciliation}

  defp action_record(assignment_id, request_id, payload_digest, decision, planner_attempt, context_result) do
    %{
      "request_id" => request_id,
      "assignment_id" => assignment_id,
      "payload_digest" => payload_digest,
      "decision" => decision,
      "context" => if(is_map(context_result), do: context_result["context"]),
      "context_digest" => if(is_map(context_result), do: context_result["context_digest"]),
      "planner_attempt" => planner_attempt,
      "status" => "intent",
      "execution_id" => nil,
      "created_at" => DateTime.utc_now() |> DateTime.to_iso8601()
    }
  end

  defp build_planner_attempt(_assignment_id, _attempt_id, nil, "authorized"), do: {:ok, nil}

  defp build_planner_attempt(assignment_id, attempt_id, metadata, outcome)
       when is_binary(assignment_id) and is_binary(attempt_id) and is_map(metadata) and
              outcome in @planner_attempt_outcomes do
    context_digest = metadata["context_digest"]
    planner_config_digest = metadata["planner_config_digest"]
    decision_digest = metadata["decision_digest"]
    token_total = metadata["token_total"]
    duration_ms = metadata["duration_ms"]
    failure_code = metadata["failure_code"]

    if valid_planner_metadata?(metadata, outcome) do
      fields = %{
        "attempt_id" => attempt_id,
        "assignment_id" => assignment_id,
        "context_digest" => context_digest,
        "planner_config_digest" => planner_config_digest,
        "decision_digest" => decision_digest,
        "outcome" => outcome,
        "failure_code" => failure_code,
        "token_total" => token_total,
        "duration_ms" => duration_ms
      }

      {:ok,
       Map.merge(fields, %{
         "payload_digest" => planner_attempt_digest(fields),
         "recorded_at" => DateTime.utc_now() |> DateTime.to_iso8601()
       })}
    else
      {:error, :invalid_planner_attempt}
    end
  end

  defp build_planner_attempt(_assignment_id, _attempt_id, _metadata, _outcome),
    do: {:error, :invalid_planner_attempt}

  defp valid_planner_metadata?(metadata, outcome) do
    Enum.all?(Map.keys(metadata), &(&1 in @planner_metadata_fields)) and
      optional_digest?(metadata["context_digest"]) and
      optional_digest?(metadata["planner_config_digest"]) and
      optional_digest?(metadata["decision_digest"]) and
      optional_non_negative_integer?(metadata["token_total"]) and
      optional_non_negative_integer?(metadata["duration_ms"]) and
      valid_failure_code?(metadata["failure_code"], outcome)
  end

  defp optional_digest?(nil), do: true
  defp optional_digest?(value), do: is_binary(value) and Regex.match?(~r/^[0-9a-f]{64}$/, value)

  defp optional_non_negative_integer?(nil), do: true
  defp optional_non_negative_integer?(value), do: is_integer(value) and value >= 0

  defp valid_failure_code?(nil, "authorized"), do: true
  defp valid_failure_code?(value, "failed"), do: valid_message_text?(value, 128)
  defp valid_failure_code?(_value, _outcome), do: false

  defp record_planner_attempt_locked(path, assignment_id, record) do
    case ensure_action_attempt_absent(Path.dirname(path), assignment_id, record["attempt_id"]) do
      :ok -> record_planner_attempt_file(path, assignment_id, record)
      {:error, reason} -> {:error, reason}
    end
  end

  defp record_planner_attempt_file(path, assignment_id, record) do
    case read_planner_attempt_file(path, assignment_id) do
      {:ok, attempts} -> record_or_replay_planner_attempt(path, assignment_id, attempts, record)
      {:error, :enoent} -> persist_planner_attempts(path, assignment_id, [record], record, :created)
      {:error, reason} -> {:error, reason}
    end
  end

  defp record_or_replay_planner_attempt(path, assignment_id, attempts, record) do
    existing = Enum.find(attempts, &(&1["attempt_id"] == record["attempt_id"]))

    cond do
      is_nil(existing) -> persist_planner_attempts(path, assignment_id, [record | attempts], record, :created)
      existing["payload_digest"] == record["payload_digest"] -> {:ok, existing, :existing}
      true -> {:error, :idempotency_conflict}
    end
  end

  defp ensure_failed_attempt_absent(directory, assignment_id, attempt_id) do
    case read_planner_attempt_file(planner_attempt_path(directory, assignment_id), assignment_id) do
      {:ok, attempts} ->
        if Enum.any?(attempts, &(&1["attempt_id"] == attempt_id)), do: {:error, :idempotency_conflict}, else: :ok

      {:error, :enoent} ->
        :ok

      {:error, reason} ->
        {:error, reason}
    end
  end

  defp ensure_action_attempt_absent(directory, assignment_id, attempt_id) do
    case read_actions(directory, assignment_id) do
      {:ok, actions} ->
        if Enum.any?(actions, &(&1["request_id"] == attempt_id)), do: {:error, :idempotency_conflict}, else: :ok

      {:error, reason} ->
        {:error, reason}
    end
  end

  defp persist_planner_attempts(path, assignment_id, attempts, record, disposition) do
    document = %{
      "schema" => "symphony.coordination-planner-attempts.v1",
      "assignment_id" => assignment_id,
      "attempts" => attempts
    }

    temporary = path <> ".tmp-" <> Integer.to_string(System.unique_integer([:positive]))

    with {:ok, file} <- :file.open(String.to_charlist(temporary), [:write, :binary, :exclusive]),
         :ok <- :file.write(file, Jason.encode!(document)),
         :ok <- :file.sync(file),
         :ok <- :file.close(file),
         :ok <- File.chmod(temporary, 0o600),
         :ok <- File.rename(temporary, path) do
      {:ok, record, disposition}
    else
      {:error, reason} ->
        File.rm(temporary)
        {:error, {:store_write_failed, reason}}
    end
  end

  defp read_planner_attempt_file(path, assignment_id) do
    with {:ok, contents} <- File.read(path),
         {:ok,
          %{
            "schema" => "symphony.coordination-planner-attempts.v1",
            "assignment_id" => ^assignment_id,
            "attempts" => attempts
          }} <- Jason.decode(contents),
         true <- is_list(attempts) and Enum.all?(attempts, &valid_planner_attempt?(&1, assignment_id)) do
      {:ok, attempts}
    else
      {:error, :enoent} -> {:error, :enoent}
      _ -> {:error, :corrupt_store}
    end
  end

  defp valid_planner_attempt?(record, assignment_id) when is_map(record) do
    fields = [
      "attempt_id",
      "assignment_id",
      "context_digest",
      "planner_config_digest",
      "decision_digest",
      "outcome",
      "failure_code",
      "token_total",
      "duration_ms",
      "payload_digest",
      "recorded_at"
    ]

    planner_attempt_shape?(record, fields, assignment_id) and planner_attempt_checksum?(record)
  end

  defp valid_planner_attempt?(_record, _assignment_id), do: false

  defp planner_attempt_shape?(record, fields, assignment_id) do
    Enum.sort(Map.keys(record)) == Enum.sort(fields) and record["assignment_id"] == assignment_id and
      valid_message_text?(record["attempt_id"], 128) and record["outcome"] in @planner_attempt_outcomes and
      valid_planner_metadata?(Map.take(record, @planner_metadata_fields), record["outcome"])
  end

  defp planner_attempt_checksum?(record) do
    is_binary(record["payload_digest"]) and Regex.match?(~r/^[0-9a-f]{64}$/, record["payload_digest"]) and
      record["payload_digest"] == planner_attempt_digest(record) and is_binary(record["recorded_at"])
  end

  defp valid_embedded_planner_attempt?(nil, _assignment_id, _attempt_id), do: true

  defp valid_embedded_planner_attempt?(record, assignment_id, attempt_id) when is_map(record),
    do: record["attempt_id"] == attempt_id and valid_planner_attempt?(record, assignment_id)

  defp valid_embedded_planner_attempt?(_record, _assignment_id, _attempt_id), do: false

  defp merge_planner_attempts(attempts) do
    Enum.reduce_while(attempts, {:ok, %{}}, fn attempt, {:ok, by_id} ->
      digest = attempt["payload_digest"]

      case Map.get(by_id, attempt["attempt_id"]) do
        nil ->
          {:cont, {:ok, Map.put(by_id, attempt["attempt_id"], attempt)}}

        %{"payload_digest" => ^digest} ->
          {:cont, {:ok, by_id}}

        _conflicting ->
          {:halt, {:error, :idempotency_conflict}}
      end
    end)
    |> case do
      {:ok, by_id} -> {:ok, Map.values(by_id)}
      {:error, reason} -> {:error, reason}
    end
  end

  defp planner_attempt_digest(record) do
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
    |> sha256()
  end

  defp transition_action(path, assignment_id, request_id, target_status, execution_id) do
    with {:ok, actions} <- read_action_file(path, assignment_id),
         index when is_integer(index) <- Enum.find_index(actions, &(&1["request_id"] == request_id)) do
      current = Enum.at(actions, index)
      transition_record(path, assignment_id, actions, index, current, target_status, execution_id)
    else
      nil -> {:error, :action_not_found}
      {:error, reason} -> {:error, reason}
    end
  end

  defp transition_record(
         _path,
         _assignment_id,
         _actions,
         _index,
         %{"status" => target_status, "execution_id" => current_execution} = current,
         target_status,
         execution_id
       )
       when is_nil(execution_id) or current_execution == execution_id,
       do: {:ok, current, :existing}

  defp transition_record(_path, _assignment_id, _actions, _index, %{"status" => "dispatched"} = current, "dispatched", nil),
    do: {:ok, current, :existing}

  defp transition_record(_path, _assignment_id, _actions, _index, _current, "dispatched", nil),
    do: {:error, :execution_id_required}

  defp transition_record(path, assignment_id, actions, index, current, target_status, execution_id) do
    current_status = current["status"]

    if target_status in Map.fetch!(@transitions, current_status) do
      updated = %{
        current
        | "status" => target_status,
          "execution_id" => execution_id || current["execution_id"]
      }

      persist_action(path, assignment_id, List.replace_at(actions, index, updated), updated, :updated)
    else
      {:error, :invalid_transition}
    end
  end

  defp reconcile_uncertain_action_locked(path, assignment_id, request_id, actor, reason, evidence_ref) do
    with {:ok, actions} <- read_action_file(path, assignment_id),
         index when is_integer(index) <- Enum.find_index(actions, &(&1["request_id"] == request_id)) do
      current = Enum.at(actions, index)
      reconcile_action_record(path, assignment_id, actions, index, current, actor, reason, evidence_ref)
    else
      nil -> {:error, :action_not_found}
      {:error, reason} -> {:error, reason}
    end
  end

  defp reconcile_action_record(path, assignment_id, actions, index, %{"status" => "uncertain"} = current, actor, reason, evidence_ref) do
    if is_nil(Map.get(current, "reconciliation")),
      do: persist_reconciliation(path, assignment_id, actions, index, current, actor, reason, evidence_ref),
      else: {:error, :invalid_reconciliation_state}
  end

  defp reconcile_action_record(_path, _assignment_id, _actions, _index, %{"status" => "blocked", "reconciliation" => %{"digest" => digest}} = current, actor, reason, evidence_ref) do
    if digest == reconciliation_record(actor, reason, evidence_ref)["digest"],
      do: {:ok, current},
      else: {:error, :reconciliation_conflict}
  end

  defp reconcile_action_record(_path, _assignment_id, _actions, _index, _current, _actor, _reason, _evidence_ref),
    do: {:error, :action_not_uncertain}

  defp persist_reconciliation(path, assignment_id, actions, index, current, actor, reason, evidence_ref) do
    reconciliation = reconciliation_record(actor, reason, evidence_ref)
    updated = current |> Map.put("status", "blocked") |> Map.put("reconciliation", reconciliation)

    case persist_action(path, assignment_id, List.replace_at(actions, index, updated), updated, :reconciled) do
      {:ok, record, _disposition} -> {:ok, record}
      {:error, failure} -> {:error, failure}
    end
  end

  defp reconciliation_record(actor, reason, evidence_ref) do
    evidence = %{
      "resolution" => "blocked",
      "actor" => actor,
      "reason" => reason,
      "evidence_ref" => evidence_ref
    }

    Map.merge(evidence, %{
      "recorded_at" => DateTime.utc_now() |> DateTime.to_iso8601(),
      "digest" => sha256(Jason.encode!(evidence))
    })
  end

  defp valid_reconciliation?(nil), do: true

  defp valid_reconciliation?(
         %{
           "resolution" => "blocked",
           "actor" => actor,
           "reason" => reason,
           "evidence_ref" => evidence_ref,
           "recorded_at" => recorded_at,
           "digest" => digest
         } = reconciliation
       ) do
    evidence = Map.take(reconciliation, ["resolution", "actor", "reason", "evidence_ref"])

    valid_message_text?(actor, 128) and valid_message_text?(reason, 2_048) and
      valid_message_text?(evidence_ref, 1_024) and is_binary(recorded_at) and
      is_binary(digest) and digest == sha256(Jason.encode!(evidence))
  end

  defp valid_reconciliation?(_reconciliation), do: false

  defp record_result_locked(path, assignment_id, execution_id, record) do
    expected_digest = record["payload_digest"]

    with {:ok, results} <- read_results_or_empty(path, assignment_id) do
      case Enum.find(results, &(&1["execution_id"] == execution_id)) do
        %{"payload_digest" => ^expected_digest} = existing ->
          {:ok, existing, :existing}

        nil ->
          document = %{
            "schema" => "symphony.agent-results.v1",
            "assignment_id" => assignment_id,
            "results" => [record | results]
          }

          persist_result(path, document, record)

        _existing ->
          {:error, :idempotency_conflict}
      end
    end
  end

  defp read_results_or_empty(path, assignment_id) do
    case read_result_file(path, assignment_id) do
      {:ok, values} -> {:ok, values}
      {:error, :enoent} -> {:ok, []}
      {:error, reason} -> {:error, reason}
    end
  end

  defp update_action_file(path, assignment_id, record) do
    case read_action_file(path, assignment_id) do
      {:ok, actions} ->
        update_action_with_history(path, assignment_id, record, actions)

      {:error, :enoent} ->
        persist_action(path, assignment_id, [record], record, :created)

      {:error, reason} ->
        {:error, reason}
    end
  end

  defp update_action_with_history(path, assignment_id, record, actions) do
    expected_digest = record["payload_digest"]

    case Enum.find(actions, &(&1["request_id"] == record["request_id"])) do
      nil ->
        persist_action_if_unclaimed(path, assignment_id, record, actions)

      %{"payload_digest" => ^expected_digest} = existing ->
        {:ok, existing, :existing}

      _existing ->
        {:error, :idempotency_conflict}
    end
  end

  defp persist_action_if_unclaimed(path, assignment_id, record, actions) do
    if Enum.any?(actions, &(&1["status"] in @pending_statuses)) do
      {:error, :action_in_progress}
    else
      persist_action(path, assignment_id, [record | actions], record, :created)
    end
  end

  defp persist_action(path, assignment_id, actions, record, disposition) do
    document = %{"schema" => @schema, "assignment_id" => assignment_id, "actions" => actions}
    encoded = Jason.encode!(document)
    temporary = path <> ".tmp-" <> Integer.to_string(System.unique_integer([:positive]))

    with {:ok, file} <- :file.open(String.to_charlist(temporary), [:write, :binary, :exclusive]),
         :ok <- :file.write(file, encoded),
         :ok <- :file.sync(file),
         :ok <- :file.close(file),
         :ok <- File.chmod(temporary, 0o600),
         :ok <- File.rename(temporary, path) do
      {:ok, record, disposition}
    else
      {:error, reason} ->
        File.rm(temporary)
        {:error, {:store_write_failed, reason}}
    end
  end

  defp persist_result(path, document, record) do
    temporary = path <> ".tmp-" <> Integer.to_string(System.unique_integer([:positive]))

    with {:ok, file} <- :file.open(String.to_charlist(temporary), [:write, :binary, :exclusive]),
         :ok <- :file.write(file, Jason.encode!(document)),
         :ok <- :file.sync(file),
         :ok <- :file.close(file),
         :ok <- File.chmod(temporary, 0o600),
         :ok <- File.rename(temporary, path) do
      {:ok, record, :created}
    else
      {:error, reason} ->
        File.rm(temporary)
        {:error, {:store_write_failed, reason}}
    end
  end

  defp read_result_file(path, assignment_id) do
    with {:ok, contents} <- File.read(path),
         {:ok, %{"schema" => "symphony.agent-results.v1", "assignment_id" => ^assignment_id, "results" => results}} <-
           Jason.decode(contents),
         true <- is_list(results) and Enum.all?(results, &valid_result_record?/1) do
      {:ok, results}
    else
      {:error, :enoent} -> {:error, :enoent}
      _ -> {:error, :corrupt_store}
    end
  end

  defp valid_result_record?(%{
         "execution_id" => execution_id,
         "payload_digest" => digest,
         "result" => result,
         "recorded_at" => recorded_at
       }) do
    with true <- is_binary(execution_id) and execution_id != "",
         true <- is_binary(digest) and Regex.match?(~r/^[0-9a-f]{64}$/, digest),
         true <- is_map(result) and is_binary(recorded_at),
         {:ok, canonical} <- encode_payload(result),
         true <- sha256(canonical) == digest do
      true
    else
      _ -> false
    end
  end

  defp valid_result_record?(_), do: false

  defp read_action_file(path, assignment_id) do
    with {:ok, contents} <- File.read(path),
         {:ok, %{"schema" => @schema, "assignment_id" => ^assignment_id, "actions" => actions}} <-
           Jason.decode(contents),
         true <- is_list(actions) and Enum.all?(actions, &valid_record?/1) do
      {:ok, actions}
    else
      {:error, :enoent} -> {:error, :enoent}
      _ -> {:error, :corrupt_store}
    end
  end

  defp valid_record?(%{} = record) do
    valid_action_record?(record) and valid_reconciliation?(Map.get(record, "reconciliation"))
  end

  defp valid_record?(_), do: false

  defp valid_action_record?(
         %{
           "request_id" => request_id,
           "assignment_id" => assignment_id,
           "payload_digest" => digest,
           "decision" => decision,
           "status" => status,
           "execution_id" => execution_id,
           "created_at" => created_at
         } = record
       ) do
    valid_action_fields?(request_id, assignment_id, digest, decision, status, execution_id, created_at) and
      valid_embedded_planner_attempt?(Map.get(record, "planner_attempt"), assignment_id, request_id) and
      valid_action_digest?(digest, decision) and
      valid_action_context?(record, assignment_id, decision)
  end

  defp valid_action_record?(_), do: false

  defp valid_action_digest?(digest, decision) do
    case encode_payload(decision) do
      {:ok, canonical} -> sha256(canonical) == digest
      {:error, _reason} -> false
    end
  end

  defp valid_action_context?(record, assignment_id, decision) when is_map(record) do
    case {Map.get(record, "context"), Map.get(record, "context_digest")} do
      {nil, nil} ->
        true

      {%{} = context, digest} when is_binary(digest) ->
        Context.verify(%{"context" => context, "context_digest" => digest}) == :ok and
          context["assignment_id"] == assignment_id and decision["context_digest"] == digest

      _ ->
        false
    end
  end

  defp record_context_locked(path, assignment_id, record) do
    expected_digest = record["context_digest"]

    case read_context_file(path, assignment_id) do
      {:ok, contexts} ->
        case Enum.find(contexts, &(&1["request_id"] == record["request_id"])) do
          %{"context_digest" => ^expected_digest} = existing ->
            {:ok, existing, :existing}

          nil ->
            persist_context(path, assignment_id, [record | contexts], record, :created)

          _conflict ->
            {:error, :idempotency_conflict}
        end

      {:error, :enoent} ->
        persist_context(path, assignment_id, [record], record, :created)

      {:error, reason} ->
        {:error, reason}
    end
  end

  defp persist_context(path, assignment_id, contexts, record, disposition) do
    document = %{
      "schema" => "symphony.coordination-contexts.v1",
      "assignment_id" => assignment_id,
      "contexts" => contexts
    }

    temporary = path <> ".tmp-" <> Integer.to_string(System.unique_integer([:positive]))

    with {:ok, file} <- :file.open(String.to_charlist(temporary), [:write, :binary, :exclusive]),
         :ok <- :file.write(file, Jason.encode!(document)),
         :ok <- :file.sync(file),
         :ok <- :file.close(file),
         :ok <- File.chmod(temporary, 0o600),
         :ok <- File.rename(temporary, path) do
      {:ok, record, disposition}
    else
      {:error, reason} ->
        File.rm(temporary)
        {:error, {:store_write_failed, reason}}
    end
  end

  defp read_context_file(path, assignment_id) do
    with {:ok, contents} <- File.read(path),
         {:ok,
          %{
            "schema" => "symphony.coordination-contexts.v1",
            "assignment_id" => ^assignment_id,
            "contexts" => contexts
          }} <- Jason.decode(contents),
         true <- is_list(contexts) and Enum.all?(contexts, &valid_context_record?(&1, assignment_id)) do
      {:ok, Enum.sort_by(contexts, & &1["recorded_at"])}
    else
      {:error, :enoent} -> {:error, :enoent}
      _ -> {:error, :corrupt_store}
    end
  end

  defp valid_context_record?(
         %{
           "request_id" => request_id,
           "assignment_id" => assignment_id,
           "context_digest" => digest,
           "context" => context,
           "payload_digest" => payload_digest,
           "recorded_at" => recorded_at
         } = record,
         assignment_id
       ) do
    Enum.sort(Map.keys(record)) ==
      Enum.sort(["request_id", "assignment_id", "context_digest", "context", "payload_digest", "recorded_at"]) and
      valid_message_text?(request_id, 128) and valid_message_text?(assignment_id, 256) and
      valid_message_text?(recorded_at, 128) and
      Context.verify(%{"context" => context, "context_digest" => digest}) == :ok and
      context["assignment_id"] == assignment_id and
      payload_digest == context_record_digest(digest, context)
  end

  defp valid_context_record?(_record, _assignment_id), do: false

  defp context_record_digest(digest, context) do
    %{"context_digest" => digest, "context" => context}
    |> Jason.encode!()
    |> sha256()
  end

  defp valid_action_fields?(request_id, assignment_id, digest, decision, status, execution_id, created_at) do
    is_binary(request_id) and is_binary(assignment_id) and is_binary(digest) and
      Regex.match?(~r/^[0-9a-f]{64}$/, digest) and is_map(decision) and is_binary(created_at) and
      status in @statuses and (is_nil(execution_id) or is_binary(execution_id))
  end

  defp validate_message_input(assignment_id, message) do
    with true <- Enum.sort(Map.keys(message)) == Enum.sort(@message_input_fields),
         true <- message["assignment_id"] == assignment_id,
         true <- valid_message_text?(message["message_id"], 128),
         true <- valid_message_text?(message["sender_execution_id"], 128),
         true <- valid_optional_message_text?(message["recipient_role"], 128),
         true <- valid_optional_message_text?(message["recipient_assignment_id"], 128),
         true <- not is_nil(message["recipient_role"]) or not is_nil(message["recipient_assignment_id"]),
         true <- message["type"] in @message_types,
         true <- is_map(message["payload"]),
         true <- valid_message_text?(message["policy_version"], 128),
         true <- valid_message_evidence_refs?(message["evidence_refs"]) do
      :ok
    else
      _ -> {:error, :invalid_message}
    end
  end

  defp valid_message_record?(record, assignment_id) when is_map(record) do
    Enum.sort(Map.keys(record)) == Enum.sort(@message_record_fields) and
      valid_message_identity?(record, assignment_id) and
      valid_message_recipient?(record) and
      valid_message_body?(record) and
      valid_message_delivery_state?(record) and
      message_digest_matches?(record)
  end

  defp valid_message_record?(_record, _assignment_id), do: false

  defp valid_message_identity?(record, assignment_id) do
    record["assignment_id"] == assignment_id and
      valid_message_text?(record["message_id"], 128) and
      valid_message_text?(record["sender_execution_id"], 128) and
      valid_message_text?(record["policy_version"], 128) and
      is_binary(record["created_at"])
  end

  defp valid_message_recipient?(record) do
    valid_optional_message_text?(record["recipient_role"], 128) and
      valid_optional_message_text?(record["recipient_assignment_id"], 128) and
      (not is_nil(record["recipient_role"]) or not is_nil(record["recipient_assignment_id"]))
  end

  defp valid_message_body?(record) do
    record["type"] in @message_types and is_map(record["payload"]) and
      valid_message_evidence_refs?(record["evidence_refs"])
  end

  defp valid_message_delivery_state?(record) do
    record["status"] in @message_statuses and
      valid_optional_message_text?(record["delivered_by"], 128) and
      valid_optional_message_text?(record["delivered_at"], 128) and
      valid_optional_message_text?(record["acknowledged_at"], 128) and
      valid_optional_message_text?(record["blocked_at"], 128) and
      delivery_state_has_owner?(record)
  end

  defp delivery_state_has_owner?(%{"status" => "queued", "delivered_by" => nil, "delivered_at" => nil}), do: true

  defp delivery_state_has_owner?(%{"status" => "delivered", "delivered_by" => owner, "delivered_at" => at}),
    do: valid_message_text?(owner, 128) and valid_message_text?(at, 128)

  defp delivery_state_has_owner?(%{
         "status" => "acknowledged",
         "delivered_by" => owner,
         "delivered_at" => delivered,
         "acknowledged_at" => acknowledged
       }) do
    valid_message_text?(owner, 128) and valid_message_text?(delivered, 128) and
      valid_message_text?(acknowledged, 128)
  end

  defp delivery_state_has_owner?(%{"status" => "blocked", "blocked_at" => at}),
    do: valid_message_text?(at, 128)

  defp delivery_state_has_owner?(_record), do: false

  defp message_digest_matches?(record) do
    with true <- is_binary(record["payload_digest"]) and Regex.match?(~r/^[0-9a-f]{64}$/, record["payload_digest"]),
         {:ok, canonical} <- record |> Map.take(@message_input_fields) |> encode_payload() do
      sha256(canonical) == record["payload_digest"]
    else
      _ -> false
    end
  end

  defp valid_message_text?(value, max_bytes) when is_binary(value),
    do: String.valid?(value) and String.trim(value) != "" and byte_size(value) <= max_bytes

  defp valid_message_text?(_value, _max_bytes), do: false

  defp valid_optional_message_text?(nil, _max_bytes), do: true
  defp valid_optional_message_text?(value, max_bytes), do: valid_message_text?(value, max_bytes)

  defp valid_message_evidence_refs?(values) when is_list(values) and length(values) <= 30 do
    Enum.all?(values, &valid_message_text?(&1, 256)) and length(values) == length(Enum.uniq(values))
  end

  defp valid_message_evidence_refs?(_values), do: false

  defp record_message_locked(path, assignment_id, record) do
    expected_digest = record["payload_digest"]

    case read_message_file(path, assignment_id) do
      {:ok, messages} ->
        case Enum.find(messages, &(&1["message_id"] == record["message_id"])) do
          %{"payload_digest" => ^expected_digest} = existing ->
            {:ok, existing, :existing}

          nil ->
            document = %{
              "schema" => "symphony.coordination-messages.v1",
              "assignment_id" => assignment_id,
              "messages" => [record | messages]
            }

            persist_message(path, document, record, :created)

          _conflict ->
            {:error, :idempotency_conflict}
        end

      {:error, :enoent} ->
        document = %{
          "schema" => "symphony.coordination-messages.v1",
          "assignment_id" => assignment_id,
          "messages" => [record]
        }

        persist_message(path, document, record, :created)

      {:error, reason} ->
        {:error, reason}
    end
  end

  defp transition_message_locked(path, assignment_id, message_id, status) do
    with {:ok, messages} <- read_message_file(path, assignment_id),
         index when is_integer(index) <- Enum.find_index(messages, &(&1["message_id"] == message_id)) do
      current = Enum.at(messages, index)
      transition_message_record(path, assignment_id, messages, index, current, status)
    else
      nil -> {:error, :message_not_found}
      {:error, :enoent} -> {:error, :message_not_found}
      {:error, reason} -> {:error, reason}
    end
  end

  defp claim_message_locked(path, assignment_id, message_id, recipient_role, execution_id) do
    with {:ok, messages} <- read_message_file(path, assignment_id),
         index when is_integer(index) <- Enum.find_index(messages, &(&1["message_id"] == message_id)) do
      current = Enum.at(messages, index)
      claim_message_record(path, assignment_id, messages, index, current, recipient_role, execution_id)
    else
      nil -> {:error, :message_not_found}
      {:error, :enoent} -> {:error, :message_not_found}
      {:error, reason} -> {:error, reason}
    end
  end

  defp claim_message_record(path, assignment_id, messages, index, current, recipient_role, execution_id) do
    recipient_matches? =
      current["recipient_role"] == recipient_role and
        (is_nil(current["recipient_assignment_id"]) or current["recipient_assignment_id"] == assignment_id)

    cond do
      not recipient_matches? ->
        {:error, :message_recipient_mismatch}

      current["status"] == "delivered" and current["delivered_by"] == execution_id ->
        {:ok, current, :existing}

      current["status"] == "delivered" ->
        {:error, :message_already_claimed}

      current["status"] != "queued" ->
        {:error, :message_not_claimable}

      true ->
        updated =
          current
          |> Map.put("status", "delivered")
          |> Map.put("delivered_by", execution_id)
          |> Map.put("delivered_at", DateTime.utc_now() |> DateTime.to_iso8601())

        persist_message_update(path, assignment_id, messages, index, updated, :claimed)
    end
  end

  defp acknowledge_message_locked(path, assignment_id, message_id, execution_id) do
    with {:ok, messages} <- read_message_file(path, assignment_id),
         index when is_integer(index) <- Enum.find_index(messages, &(&1["message_id"] == message_id)) do
      current = Enum.at(messages, index)

      case {current["status"], current["delivered_by"]} do
        {"acknowledged", ^execution_id} ->
          {:ok, current, :existing}

        {"delivered", ^execution_id} ->
          updated =
            current
            |> Map.put("status", "acknowledged")
            |> Map.put("acknowledged_at", DateTime.utc_now() |> DateTime.to_iso8601())

          persist_message_update(path, assignment_id, messages, index, updated, :updated)

        {"delivered", _other_owner} ->
          {:error, :message_claim_mismatch}

        _ ->
          {:error, :message_not_acknowledgeable}
      end
    else
      nil -> {:error, :message_not_found}
      {:error, :enoent} -> {:error, :message_not_found}
      {:error, reason} -> {:error, reason}
    end
  end

  defp persist_message_update(path, assignment_id, messages, index, updated, disposition) do
    document = %{
      "schema" => "symphony.coordination-messages.v1",
      "assignment_id" => assignment_id,
      "messages" => List.replace_at(messages, index, updated)
    }

    persist_message(path, document, updated, disposition)
  end

  defp transition_message_record(_path, _assignment_id, _messages, _index, %{"status" => status} = current, status),
    do: {:ok, current, :existing}

  defp transition_message_record(path, assignment_id, messages, index, current, status) do
    if status in Map.fetch!(@message_transitions, current["status"]) do
      timestamp = DateTime.utc_now() |> DateTime.to_iso8601()
      updated = Map.put(current, "status", status) |> Map.put(message_timestamp_field(status), timestamp)
      document = %{"schema" => "symphony.coordination-messages.v1", "assignment_id" => assignment_id, "messages" => List.replace_at(messages, index, updated)}
      persist_message(path, document, updated, :updated)
    else
      {:error, :invalid_message_transition}
    end
  end

  defp message_timestamp_field("delivered"), do: "delivered_at"
  defp message_timestamp_field("acknowledged"), do: "acknowledged_at"
  defp message_timestamp_field("blocked"), do: "blocked_at"

  defp persist_message(path, document, record, disposition) do
    temporary = path <> ".tmp-" <> Integer.to_string(System.unique_integer([:positive]))

    with {:ok, file} <- :file.open(String.to_charlist(temporary), [:write, :binary, :exclusive]),
         :ok <- :file.write(file, Jason.encode!(document)),
         :ok <- :file.sync(file),
         :ok <- :file.close(file),
         :ok <- File.chmod(temporary, 0o600),
         :ok <- File.rename(temporary, path) do
      {:ok, record, disposition}
    else
      {:error, reason} ->
        File.rm(temporary)
        {:error, {:store_write_failed, reason}}
    end
  end

  defp read_message_file(path, assignment_id) do
    with {:ok, contents} <- File.read(path),
         {:ok,
          %{
            "schema" => "symphony.coordination-messages.v1",
            "assignment_id" => ^assignment_id,
            "messages" => messages
          }} <- Jason.decode(contents),
         true <- is_list(messages) and Enum.all?(messages, &valid_message_record?(&1, assignment_id)) do
      {:ok, messages}
    else
      {:error, :enoent} -> {:error, :enoent}
      _ -> {:error, :corrupt_store}
    end
  end

  defp ensure_root(root) do
    expanded = Path.expand(root)

    with :ok <- File.mkdir_p(expanded),
         {:ok, canonical} <- SymphonyElixir.PathSafety.canonicalize(expanded),
         true <- canonical == expanded,
         {:ok, %File.Stat{type: :directory}} <- File.lstat(expanded),
         :ok <- File.chmod(expanded, 0o700) do
      {:ok, expanded}
    else
      false -> {:error, :unsafe_store_root}
      {:error, reason} -> {:error, {:unsafe_store_root, reason}}
      _ -> {:error, :unsafe_store_root}
    end
  end

  defp existing_root(root) do
    expanded = Path.expand(root)

    case File.lstat(expanded) do
      {:error, :enoent} ->
        {:ok, nil}

      {:ok, %File.Stat{type: :directory}} ->
        with {:ok, canonical} <- SymphonyElixir.PathSafety.canonicalize(expanded),
             true <- canonical == expanded do
          {:ok, expanded}
        else
          false -> {:error, :unsafe_store_root}
          {:error, reason} -> {:error, {:unsafe_store_root, reason}}
        end

      {:ok, _other} ->
        {:error, :unsafe_store_root}

      {:error, reason} ->
        {:error, {:unsafe_store_root, reason}}
    end
  rescue
    _error -> {:error, :unsafe_store_root}
  end

  defp with_lock(path, callback) do
    lock_path = path <> ".lock"

    case File.open(lock_path, [:write, :exclusive]) do
      {:ok, file} ->
        try do
          :file.sync(file)
          callback.()
        after
          File.close(file)
          File.rm(lock_path)
        end

      {:error, :eexist} ->
        {:error, :action_store_busy}

      {:error, reason} ->
        {:error, {:action_store_lock_failed, reason}}
    end
  end

  defp action_path(directory, assignment_id) do
    Path.join(directory, sha256(assignment_id) <> ".json")
  end

  defp context_path(directory, assignment_id) do
    Path.join(directory, sha256(assignment_id) <> ".contexts.json")
  end

  defp result_path(directory, assignment_id) do
    Path.join(directory, sha256(assignment_id) <> ".results.json")
  end

  defp message_path(directory, assignment_id) do
    Path.join(directory, sha256(assignment_id) <> ".messages.json")
  end

  defp planner_attempt_path(directory, assignment_id) do
    Path.join(directory, sha256(assignment_id) <> ".planner-attempts.json")
  end

  defp encode_payload(decision) do
    {:ok, Jason.encode!(decision)}
  rescue
    _ -> {:error, :invalid_action}
  end

  defp sha256(value), do: :crypto.hash(:sha256, value) |> Base.encode16(case: :lower)
end
