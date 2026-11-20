defmodule SymphonyElixir.Coordination.Store do
  @moduledoc "Durable, idempotent storage for host-authorized coordination actions."

  @schema "symphony.coordination-actions.v1"
  @statuses ["intent", "dispatched", "uncertain", "completed", "blocked"]
  @transitions %{
    "intent" => ["dispatched", "uncertain", "blocked"],
    "dispatched" => ["uncertain", "completed", "blocked"],
    "uncertain" => ["completed", "blocked"],
    "completed" => [],
    "blocked" => []
  }

  @spec prepare_action(Path.t(), String.t(), String.t(), map()) ::
          {:ok, map(), :created | :existing} | {:error, atom() | term()}
  def prepare_action(root, assignment_id, request_id, decision)
      when is_binary(root) and is_binary(assignment_id) and is_binary(request_id) and is_map(decision) do
    with true <- String.valid?(assignment_id) and String.valid?(request_id),
         true <- String.trim(assignment_id) != "" and String.trim(request_id) != "",
         {:ok, canonical} <- encode_payload(decision),
         {:ok, directory} <- ensure_root(root) do
      payload_digest = sha256(canonical)
      record = action_record(assignment_id, request_id, payload_digest, decision)
      action_path = action_path(directory, assignment_id)

      with_lock(action_path, fn ->
        update_action_file(action_path, assignment_id, record)
      end)
    else
      false -> {:error, :invalid_action}
      {:error, reason} -> {:error, reason}
    end
  rescue
    error -> {:error, {:store_failure, error.__struct__}}
  end

  def prepare_action(_root, _assignment_id, _request_id, _decision),
    do: {:error, :invalid_action}

  @spec list_actions(Path.t(), String.t()) :: {:ok, [map()]} | {:error, atom() | term()}
  def list_actions(root, assignment_id) when is_binary(root) and is_binary(assignment_id) do
    with {:ok, directory} <- ensure_root(root) do
      path = action_path(directory, assignment_id)

      case read_action_file(path, assignment_id) do
        {:ok, actions} -> {:ok, actions}
        {:error, :enoent} -> {:ok, []}
        {:error, reason} -> {:error, reason}
      end
    end
  rescue
    error -> {:error, {:store_failure, error.__struct__}}
  end

  def list_actions(_root, _assignment_id), do: {:error, :invalid_action}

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

  defp action_record(assignment_id, request_id, payload_digest, decision) do
    %{
      "request_id" => request_id,
      "assignment_id" => assignment_id,
      "payload_digest" => payload_digest,
      "decision" => decision,
      "status" => "intent",
      "execution_id" => nil,
      "created_at" => DateTime.utc_now() |> DateTime.to_iso8601()
    }
  end

  defp transition_action(path, assignment_id, request_id, target_status, execution_id) do
    with {:ok, actions} <- read_action_file(path, assignment_id),
         index when is_integer(index) <- Enum.find_index(actions, &(&1["request_id"] == request_id)) do
      current = Enum.at(actions, index)
      current_status = current["status"]
      current_execution = current["execution_id"]

      cond do
        current_status == target_status and
            (is_nil(execution_id) or current_execution == execution_id) ->
          {:ok, current, :existing}

        current_status == "dispatched" and target_status == "dispatched" and is_nil(execution_id) ->
          {:ok, current, :existing}

        target_status not in Map.fetch!(@transitions, current_status) ->
          {:error, :invalid_transition}

        target_status == "dispatched" and is_nil(execution_id) ->
          {:error, :execution_id_required}

        true ->
          updated = %{
            current
            | "status" => target_status,
              "execution_id" => execution_id || current_execution
          }

          updated_actions = List.replace_at(actions, index, updated)
          persist_action(path, assignment_id, updated_actions, updated, :updated)
      end
    else
      nil -> {:error, :action_not_found}
      {:error, reason} -> {:error, reason}
    end
  end

  defp update_action_file(path, assignment_id, record) do
    expected_digest = record["payload_digest"]

    case read_action_file(path, assignment_id) do
      {:ok, actions} ->
        case Enum.find(actions, &(&1["request_id"] == record["request_id"])) do
          nil ->
            persist_action(path, assignment_id, [record | actions], record, :created)

          %{"payload_digest" => ^expected_digest} = existing ->
            {:ok, existing, :existing}

          _existing ->
            {:error, :idempotency_conflict}
        end

      {:error, :enoent} ->
        persist_action(path, assignment_id, [record], record, :created)

      {:error, reason} ->
        {:error, reason}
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

  defp valid_record?(%{
         "request_id" => request_id,
         "assignment_id" => assignment_id,
         "payload_digest" => digest,
         "decision" => decision,
         "status" => status,
         "execution_id" => execution_id,
         "created_at" => created_at
       }) do
    is_binary(request_id) and is_binary(assignment_id) and is_binary(digest) and
      Regex.match?(~r/^[0-9a-f]{64}$/, digest) and is_map(decision) and is_binary(created_at) and
      status in @statuses and (is_nil(execution_id) or is_binary(execution_id))
  end

  defp valid_record?(_), do: false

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

  defp encode_payload(decision) do
    {:ok, Jason.encode!(decision)}
  rescue
    _ -> {:error, :invalid_action}
  end

  defp sha256(value), do: :crypto.hash(:sha256, value) |> Base.encode16(case: :lower)
end
