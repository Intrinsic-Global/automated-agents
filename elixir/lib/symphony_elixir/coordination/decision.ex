defmodule SymphonyElixir.Coordination.Decision do
  @moduledoc "Validates model-proposed coordination decisions against a host-built context."

  alias SymphonyElixir.Coordination.Context

  @schema "symphony.coordinator-decision.v1"
  @fields [
    "schema",
    "assignment_id",
    "context_digest",
    "action",
    "agent_role",
    "target_agent",
    "prompt",
    "reason",
    "expected_result",
    "evidence_refs",
    "proposed_scope",
    "confidence"
  ]

  @spec validate(map(), map()) :: {:ok, map()} | {:error, atom()}
  def validate(decision, context_result), do: validate(decision, context_result, [])

  @spec validate(map(), map(), keyword()) :: {:ok, map()} | {:error, atom()}
  def validate(decision, context_result, opts) when is_map(decision) and is_map(context_result) do
    context = context_result["context"]
    expected_digest = context_result["context_digest"]
    max_prompt_bytes = Keyword.get(opts, :max_prompt_bytes, 8_000)

    with true <- is_map(context),
         :ok <- Context.verify(context_result),
         true <- is_integer(max_prompt_bytes) and max_prompt_bytes > 0,
         true <- exact_fields?(decision, @fields),
         true <- decision["schema"] == @schema,
         true <- decision["assignment_id"] == context["assignment_id"],
         true <- decision["context_digest"] == expected_digest and valid_digest?(expected_digest),
         true <- decision["action"] in context["allowed_actions"],
         true <- decision["agent_role"] in context["allowed_roles"],
         :ok <- validate_target(decision["action"], decision["target_agent"], context["allowed_targets"]),
         :ok <- validate_text(decision["prompt"], max_prompt_bytes),
         :ok <- validate_text(decision["reason"], 2_000),
         :ok <- validate_text(decision["expected_result"], 2_000),
         true <- decision["confidence"] in ["low", "medium", "high"],
         {:ok, evidence_refs} <- validate_text_list(decision["evidence_refs"], 30, 256),
         true <- Enum.all?(evidence_refs, &(&1 in evidence_refs(context))),
         {:ok, proposed_scope} <- validate_text_list(decision["proposed_scope"], 50, 512),
         true <- Enum.all?(proposed_scope, &(&1 in context["allowed_scope"])) do
      {:ok, decision}
    else
      false -> {:error, :invalid_decision}
      {:error, reason} -> {:error, reason}
    end
  end

  def validate(_decision, _context, _opts), do: {:error, :invalid_decision}

  defp validate_target(action, target, allowed_targets)
       when action in ["delegate", "reconcile"] and is_binary(target) do
    if target in allowed_targets, do: :ok, else: {:error, :unauthorized_target}
  end

  defp validate_target(action, nil, _allowed_targets) when action in ["delegate", "reconcile"],
    do: {:error, :delegate_target_required}

  defp validate_target(action, nil, _allowed_targets) when is_binary(action), do: :ok
  defp validate_target(_action, _target, _allowed_targets), do: {:error, :invalid_decision}

  defp validate_text(value, max_bytes) when is_binary(value) do
    if String.valid?(value) and String.trim(value) != "" and byte_size(value) <= max_bytes do
      :ok
    else
      {:error, :invalid_decision}
    end
  end

  defp validate_text(_, _), do: {:error, :invalid_decision}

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
      {:error, :invalid_decision}
    end
  end

  defp validate_text_list(_, _, _), do: {:error, :invalid_decision}

  defp evidence_refs(%{"evidence" => evidence}) when is_list(evidence),
    do: Enum.map(evidence, & &1["ref"])

  defp valid_digest?(digest), do: is_binary(digest) and Regex.match?(~r/^[0-9a-f]{64}$/, digest)

  defp exact_fields?(map, fields), do: map |> Map.keys() |> Enum.sort() == Enum.sort(fields)
end
