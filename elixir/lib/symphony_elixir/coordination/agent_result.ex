defmodule SymphonyElixir.Coordination.AgentResult do
  @moduledoc "Validates the advisory structured result returned by an existing worker."

  @schema "symphony.agent-result.v1"
  @fields [
    "schema",
    "assignment_id",
    "agent_role",
    "outcome",
    "summary",
    "candidate",
    "findings",
    "requests",
    "evidence_refs"
  ]
  @result_outcomes ["completed", "review_requested", "candidate_ready", "blocked", "failed", "delegated"]
  @request_types ["independent_review", "specialist_investigation", "clarification", "evidence_request"]
  @max_output_bytes 16_384

  @spec output_schema() :: map()
  @spec output_schema(String.t()) :: map()
  def output_schema(role \\ "coding") when is_binary(role) and role != "" do
    %{
      "type" => "object",
      "additionalProperties" => false,
      "required" => @fields,
      "properties" => %{
        "schema" => %{"type" => "string", "enum" => [@schema]},
        "assignment_id" => %{"type" => "string"},
        "agent_role" => %{"type" => "string", "enum" => [role]},
        "outcome" => %{"type" => "string", "enum" => @result_outcomes},
        "summary" => %{"type" => "string"},
        "candidate" => %{
          "type" => ["object", "null"],
          "additionalProperties" => false,
          "required" => ["commit", "tree", "base_commit"],
          "properties" => %{
            "commit" => %{
              "type" => "string",
              "description" => "The exact commit ID currently pointed to by symphony/<issue> in this JJ workspace."
            },
            "tree" => %{
              "type" => "string",
              "description" => "The Git tree object ID for that exact commit."
            },
            "base_commit" => %{
              "type" => "string",
              "description" => "The pinned commit ID pointed to by symphony-base in this JJ workspace."
            }
          }
        },
        "findings" => %{
          "type" => "array",
          "items" => %{
            "type" => "object",
            "additionalProperties" => false,
            "required" => ["id", "severity", "summary", "evidence_refs"],
            "properties" => %{
              "id" => %{"type" => "string"},
              "severity" => %{"type" => "string", "enum" => ["low", "medium", "high", "critical"]},
              "summary" => %{"type" => "string"},
              "evidence_refs" => %{"type" => "array", "items" => %{"type" => "string"}}
            }
          }
        },
        "requests" => %{
          "type" => "array",
          "items" => %{
            "type" => "object",
            "additionalProperties" => false,
            "required" => ["type", "scope"],
            "properties" => %{
              "type" => %{"type" => "string", "enum" => @request_types},
              "scope" => %{"type" => "string"}
            }
          }
        },
        "evidence_refs" => %{"type" => "array", "items" => %{"type" => "string"}}
      }
    }
  end

  @spec extract(term(), String.t(), [String.t()]) ::
          {:ok, map()} | {:error, :unstructured_result | :invalid_result}
  def extract(%{"method" => "item/completed", "params" => %{"item" => %{"type" => "agentMessage", "text" => text}}}, assignment_id, allowed_roles)
      when is_binary(text) and is_binary(assignment_id) and is_list(allowed_roles) do
    if byte_size(text) <= @max_output_bytes do
      with {:ok, decoded} when is_map(decoded) <- Jason.decode(String.trim(text)),
           {:ok, result} <- validate(decoded, assignment_id, allowed_roles) do
        {:ok, result}
      else
        _ -> {:error, :invalid_result}
      end
    else
      {:error, :invalid_result}
    end
  end

  def extract(_event, _assignment_id, _allowed_roles), do: {:error, :unstructured_result}

  @spec validate(map(), String.t(), [String.t()]) :: {:ok, map()} | {:error, atom()}
  def validate(result, assignment_id, allowed_roles)
      when is_map(result) and is_binary(assignment_id) and is_list(allowed_roles) do
    with true <- exact_fields?(result, @fields),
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
    end
  end

  def validate(_result, _assignment_id, _allowed_roles), do: {:error, :invalid_agent_result}

  defp validate_candidate(nil), do: :ok

  defp validate_candidate(candidate) when is_map(candidate) do
    fields = ["commit", "tree", "base_commit"]

    if exact_fields?(candidate, fields) and
         Enum.all?(Map.values(candidate), &valid_object_id?/1) do
      :ok
    else
      {:error, :invalid_agent_result}
    end
  end

  defp validate_candidate(_), do: {:error, :invalid_agent_result}

  defp validate_findings(findings, allowed_refs) when is_list(findings) and length(findings) <= 50 do
    fields = ["id", "severity", "summary", "evidence_refs"]

    Enum.reduce_while(findings, {:ok, []}, fn finding, {:ok, acc} ->
      with true <- is_map(finding),
           true <- exact_fields?(finding, fields),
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
    fields = ["type", "scope"]

    if Enum.all?(requests, fn request ->
         is_map(request) and exact_fields?(request, fields) and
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

  defp exact_fields?(map, fields), do: map |> Map.keys() |> Enum.sort() == Enum.sort(fields)

  defp valid_object_id?(value), do: is_binary(value) and Regex.match?(~r/^[0-9a-f]{40}$/, value)
end
