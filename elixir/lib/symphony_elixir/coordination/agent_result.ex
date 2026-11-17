defmodule SymphonyElixir.Coordination.AgentResult do
  @moduledoc "Validates the advisory structured result returned by an existing worker."

  @schema "symphony.agent-result.v1"
  @fields MapSet.new([
            "schema",
            "assignment_id",
            "agent_role",
            "outcome",
            "summary",
            "candidate",
            "findings",
            "requests",
            "evidence_refs"
          ])
  @result_outcomes ["completed", "review_requested", "candidate_ready", "blocked", "failed", "delegated"]
  @request_types ["independent_review", "specialist_investigation", "clarification", "evidence_request"]

  @spec validate(map(), String.t(), [String.t()]) :: {:ok, map()} | {:error, atom()}
  def validate(result, assignment_id, allowed_roles)
      when is_map(result) and is_binary(assignment_id) and is_list(allowed_roles) do
    with true <- MapSet.new(Map.keys(result)) == @fields,
         true <- result["schema"] == @schema,
         true <- result["assignment_id"] == assignment_id,
         true <- result["agent_role"] in allowed_roles,
         true <- result["outcome"] in @result_outcomes,
         :ok <- validate_text(result["summary"], 4_096),
         :ok <- validate_candidate(result["candidate"]),
         {:ok, evidence_refs} <- validate_text_list(result["evidence_refs"], 30, 256),
         {:ok, _findings} <- validate_findings(result["findings"], evidence_refs),
         {:ok, _requests} <- validate_requests(result["requests"]) do
      {:ok, result}
    else
      false -> {:error, :invalid_agent_result}
      {:error, reason} -> {:error, reason}
      _ -> {:error, :invalid_agent_result}
    end
  end

  def validate(_result, _assignment_id, _allowed_roles), do: {:error, :invalid_agent_result}

  defp validate_candidate(nil), do: :ok

  defp validate_candidate(candidate) when is_map(candidate) do
    fields = MapSet.new(["commit", "tree", "base_commit"])

    if MapSet.new(Map.keys(candidate)) == fields and
         Enum.all?(Map.values(candidate), &valid_object_id?/1) do
      :ok
    else
      {:error, :invalid_agent_result}
    end
  end

  defp validate_candidate(_), do: {:error, :invalid_agent_result}

  defp validate_findings(findings, allowed_refs) when is_list(findings) and length(findings) <= 50 do
    fields = MapSet.new(["id", "severity", "summary", "evidence_refs"])

    Enum.reduce_while(findings, {:ok, []}, fn finding, {:ok, acc} ->
      with true <- is_map(finding),
           true <- MapSet.new(Map.keys(finding)) == fields,
           :ok <- validate_text(finding["id"], 128),
           true <- finding["severity"] in ["low", "medium", "high", "critical"],
           :ok <- validate_text(finding["summary"], 2_048),
           {:ok, refs} <- validate_text_list(finding["evidence_refs"], 30, 256),
           true <- Enum.all?(refs, &(&1 in allowed_refs)) do
        {:cont, {:ok, [finding | acc]}}
      else
        _ -> {:halt, {:error, :invalid_agent_result}}
      end
    end)
    |> case do
      {:ok, normalized} -> {:ok, Enum.reverse(normalized)}
      error -> error
    end
  end

  defp validate_findings(_, _), do: {:error, :invalid_agent_result}

  defp validate_requests(requests) when is_list(requests) and length(requests) <= 20 do
    fields = MapSet.new(["type", "scope"])

    if Enum.all?(requests, fn request ->
         is_map(request) and MapSet.new(Map.keys(request)) == fields and
           request["type"] in @request_types and validate_text(request["scope"], 512) == :ok
       end) do
      {:ok, requests}
    else
      {:error, :invalid_agent_result}
    end
  end

  defp validate_requests(_), do: {:error, :invalid_agent_result}

  defp validate_text_list(values, max_items, max_bytes)
       when is_list(values) and length(values) <= max_items do
    valid? =
      Enum.all?(values, fn value ->
        is_binary(value) and String.valid?(value) and String.trim(value) != "" and
          byte_size(value) <= max_bytes
      end)

    if valid? and length(values) == length(Enum.uniq(values)) do
      {:ok, values}
    else
      {:error, :invalid_agent_result}
    end
  end

  defp validate_text_list(_, _, _), do: {:error, :invalid_agent_result}

  defp validate_text(value, max_bytes) when is_binary(value) do
    if String.valid?(value) and String.trim(value) != "" and byte_size(value) <= max_bytes do
      :ok
    else
      {:error, :invalid_agent_result}
    end
  end

  defp validate_text(_, _), do: {:error, :invalid_agent_result}

  defp valid_object_id?(value), do: is_binary(value) and Regex.match?(~r/^[0-9a-f]{40}$/, value)
end
