defmodule SymphonyElixir.Coordination.Context do
  @moduledoc """
  Builds a bounded, deterministic snapshot for one coordination decision.

  Linear text and evidence summaries are task data. The context builder never
  treats them as policy and rejects oversized input instead of truncating it.
  """

  alias SymphonyElixir.Tracker.Issue

  @schema "symphony.coordination-context.v1"
  @actions ["continue", "delegate", "request_review", "reconcile", "block", "complete"]
  @max_context_bytes 32_768
  @max_evidence 50
  @max_scope_items 50
  @max_roles 20
  @max_targets 50
  @max_text_bytes 16_384
  @context_fields [
    "schema",
    "assignment_id",
    "policy_version",
    "allowed_actions",
    "allowed_roles",
    "allowed_targets",
    "allowed_scope",
    "linear",
    "execution",
    "evidence"
  ]
  @linear_fields [
    "id",
    "identifier",
    "title",
    "description",
    "state",
    "labels",
    "blocked_by",
    "comments",
    "updated_at"
  ]
  @blocker_fields ["id", "identifier", "state"]
  @comment_fields ["body", "created_at", "user_id"]
  @execution_fields ["execution_id", "agent_role", "status", "outcome", "summary", "findings", "requests"]
  @finding_fields ["id", "severity", "summary", "evidence_refs"]
  @request_fields ["type", "scope"]
  @evidence_fields ["ref", "kind", "status", "summary", "digest"]

  @type result :: %{required(String.t()) => term()}

  @spec verify(map()) :: :ok | {:error, :invalid_context}
  def verify(%{"context" => context, "context_digest" => digest}) when is_map(context) do
    with true <- exact_fields?(context, @context_fields),
         true <- context["schema"] == @schema,
         true <- valid_digest?(digest),
         true <- valid_context_shape?(context),
         true <- digest_matches?(context, digest) do
      :ok
    else
      _ -> {:error, :invalid_context}
    end
  end

  def verify(_), do: {:error, :invalid_context}

  @spec build(map(), Issue.t(), map(), [map()]) :: {:ok, result()} | {:error, atom()}
  def build(assignment, issue, execution, evidence), do: build(assignment, issue, execution, evidence, [])

  @spec build(map(), Issue.t(), map(), [map()], keyword()) :: {:ok, result()} | {:error, atom()}
  def build(assignment, %Issue{} = issue, execution, evidence, opts)
      when is_map(assignment) and is_map(execution) and is_list(evidence) do
    max_context_bytes = Keyword.get(opts, :max_context_bytes, @max_context_bytes)

    with true <- is_integer(max_context_bytes) and max_context_bytes > 0,
         {:ok, normalized_assignment} <- normalize_assignment(assignment),
         {:ok, normalized_issue} <- normalize_issue(issue),
         {:ok, normalized_execution} <- normalize_execution(execution),
         {:ok, normalized_evidence} <- normalize_evidence(evidence),
         context = %{
           "schema" => @schema,
           "assignment_id" => normalized_assignment["assignment_id"],
           "policy_version" => normalized_assignment["policy_version"],
           "allowed_actions" => normalized_assignment["allowed_actions"],
           "allowed_roles" => normalized_assignment["allowed_roles"],
           "allowed_targets" => normalized_assignment["allowed_targets"],
           "allowed_scope" => normalized_assignment["allowed_scope"],
           "linear" => normalized_issue,
           "execution" => normalized_execution,
           "evidence" => normalized_evidence
         },
         encoded = canonical_json(context),
         true <- byte_size(encoded) <= max_context_bytes do
      {:ok, %{"context" => context, "context_digest" => sha256(encoded)}}
    else
      false -> {:error, :context_too_large}
      {:error, reason} -> {:error, reason}
    end
  end

  def build(_assignment, _issue, _execution, _evidence, _opts), do: {:error, :invalid_context}

  defp normalize_assignment(assignment) do
    allowed = ["assignment_id", "policy_version", "allowed_actions", "allowed_roles", "allowed_targets", "allowed_scope"]

    with true <- keys_within?(assignment, allowed),
         {:ok, assignment_id} <- required_text(assignment["assignment_id"], 128),
         {:ok, policy_version} <- required_text(assignment["policy_version"], 128),
         {:ok, actions} <- enum_list(assignment["allowed_actions"], @actions, length(@actions)),
         true <- actions != [],
         {:ok, roles} <- text_list(assignment["allowed_roles"], @max_roles, 128),
         true <- roles != [],
         {:ok, targets} <- normalize_targets(assignment["allowed_targets"]),
         {:ok, scope} <- text_list(assignment["allowed_scope"], @max_scope_items, 512) do
      {:ok,
       %{
         "assignment_id" => assignment_id,
         "policy_version" => policy_version,
         "allowed_actions" => Enum.sort(actions),
         "allowed_roles" => Enum.sort(roles),
         "allowed_targets" => Enum.sort(targets),
         "allowed_scope" => Enum.sort(scope)
       }}
    else
      false -> {:error, :invalid_context}
      {:error, reason} -> {:error, reason}
    end
  end

  defp normalize_issue(%Issue{} = issue) do
    with {:ok, id} <- required_text(issue.id, 256),
         {:ok, identifier} <- required_text(issue.identifier, 128),
         {:ok, title} <- required_text(issue.title, 2_048),
         {:ok, description} <- optional_text(issue.description, @max_text_bytes),
         {:ok, state} <- required_text(issue.state, 128),
         {:ok, labels} <- text_list(issue.labels, 100, 128),
         {:ok, blocked_by} <- normalize_blockers(issue.blocked_by),
         {:ok, comments} <- normalize_comments(issue.comments),
         {:ok, updated_at} <- timestamp(issue.updated_at) do
      {:ok,
       %{
         "id" => id,
         "identifier" => identifier,
         "title" => title,
         "description" => description,
         "state" => state,
         "labels" => Enum.sort(labels),
         "blocked_by" => blocked_by,
         "comments" => comments,
         "updated_at" => updated_at
       }}
    else
      {:error, reason} -> {:error, reason}
    end
  end

  defp normalize_blockers(blockers) when is_list(blockers) and length(blockers) <= 100 do
    blockers
    |> Enum.reduce_while({:ok, []}, fn blocker, {:ok, acc} ->
      id = blocker_value(blocker, :id)
      identifier = blocker_value(blocker, :identifier)
      state = blocker_value(blocker, :state)

      with {:ok, id} <- optional_text(id, 256),
           {:ok, identifier} <- optional_text(identifier, 128),
           {:ok, state} <- optional_text(state, 128),
           true <- not is_nil(id) or not is_nil(identifier) do
        item = %{"id" => id, "identifier" => identifier, "state" => state}
        {:cont, {:ok, [item | acc]}}
      else
        false -> {:halt, {:error, :invalid_context}}
        {:error, reason} -> {:halt, {:error, reason}}
      end
    end)
    |> case do
      {:ok, normalized} ->
        sorted = Enum.sort_by(normalized, &{&1["identifier"] || "", &1["id"] || ""})
        {:ok, sorted}

      error ->
        error
    end
  end

  defp normalize_blockers(_), do: {:error, :invalid_context}

  defp normalize_comments(comments) when is_list(comments) and length(comments) <= 20 do
    comments
    |> Enum.reduce_while({:ok, []}, fn comment, {:ok, acc} ->
      body = comment_value(comment, :body)
      created_at = comment_value(comment, :created_at)
      user_id = comment_value(comment, :user_id)

      with {:ok, body} <- required_text(body, 2_048),
           {:ok, created_at} <- optional_timestamp(created_at),
           {:ok, user_id} <- optional_text(user_id, 256) do
        value = %{"body" => body, "created_at" => created_at, "user_id" => user_id}
        {:cont, {:ok, [value | acc]}}
      else
        {:error, reason} -> {:halt, {:error, reason}}
      end
    end)
    |> case do
      {:ok, normalized} ->
        comments =
          normalized
          |> Enum.reverse()
          |> Enum.sort_by(&(&1["created_at"] || ""), :desc)
          |> Enum.take(8)

        {:ok, comments}

      error ->
        error
    end
  end

  defp normalize_comments(_), do: {:error, :invalid_context}

  defp comment_value(comment, key) when is_map(comment),
    do: Map.get(comment, key) || Map.get(comment, Atom.to_string(key))

  defp comment_value(_comment, _key), do: nil

  defp normalize_execution(execution) do
    with true <- keys_within?(execution, @execution_fields),
         {:ok, execution_id} <- optional_text(execution["execution_id"], 128),
         {:ok, agent_role} <- optional_text(execution["agent_role"], 128),
         {:ok, status} <- optional_text(execution["status"], 128),
         {:ok, outcome} <- optional_text(execution["outcome"], 128),
         {:ok, summary} <- optional_text(execution["summary"], 2_048),
         {:ok, findings} <- normalize_findings(Map.get(execution, "findings", [])),
         {:ok, requests} <- normalize_requests(Map.get(execution, "requests", [])) do
      {:ok,
       %{
         "execution_id" => execution_id,
         "agent_role" => agent_role,
         "status" => status,
         "outcome" => outcome,
         "summary" => summary,
         "findings" => findings,
         "requests" => requests
       }}
    else
      false -> {:error, :invalid_context}
      {:error, reason} -> {:error, reason}
    end
  end

  defp normalize_findings(findings) when is_list(findings) and length(findings) <= 50 do
    Enum.reduce_while(findings, {:ok, []}, fn finding, {:ok, acc} ->
      with true <- is_map(finding) and exact_fields?(finding, @finding_fields),
           {:ok, id} <- required_text(finding["id"], 128),
           true <- finding["severity"] in ["low", "medium", "high", "critical"],
           {:ok, summary} <- required_text(finding["summary"], 2_048),
           {:ok, refs} <- text_list(finding["evidence_refs"], 30, 256) do
        normalized = %{
          "id" => id,
          "severity" => finding["severity"],
          "summary" => summary,
          "evidence_refs" => refs
        }

        {:cont, {:ok, [normalized | acc]}}
      else
        _ -> {:halt, {:error, :invalid_context}}
      end
    end)
    |> case do
      {:ok, normalized} -> {:ok, Enum.reverse(normalized)}
      error -> error
    end
  end

  defp normalize_findings(_), do: {:error, :invalid_context}

  defp normalize_requests(requests) when is_list(requests) and length(requests) <= 20 do
    Enum.reduce_while(requests, {:ok, []}, fn request, {:ok, acc} ->
      with true <- is_map(request) and exact_fields?(request, @request_fields),
           true <- request["type"] in ["independent_review", "specialist_investigation", "clarification", "evidence_request"],
           {:ok, scope} <- required_text(request["scope"], 512) do
        {:cont, {:ok, [%{"type" => request["type"], "scope" => scope} | acc]}}
      else
        _ -> {:halt, {:error, :invalid_context}}
      end
    end)
    |> case do
      {:ok, normalized} -> {:ok, Enum.reverse(normalized)}
      error -> error
    end
  end

  defp normalize_requests(_), do: {:error, :invalid_context}

  defp normalize_evidence(evidence) when length(evidence) <= @max_evidence do
    evidence
    |> Enum.reduce_while({:ok, []}, fn record, {:ok, acc} ->
      case normalize_evidence_record(record) do
        {:ok, normalized} -> {:cont, {:ok, [normalized | acc]}}
        {:error, reason} -> {:halt, {:error, reason}}
      end
    end)
    |> case do
      {:ok, normalized} ->
        {:ok, Enum.sort_by(normalized, &{&1["kind"], &1["ref"]})}

      error ->
        error
    end
  end

  defp normalize_evidence(_), do: {:error, :invalid_context}

  defp normalize_targets(nil), do: {:ok, []}
  defp normalize_targets(targets), do: text_list(targets, @max_targets, 128)

  defp normalize_evidence_record(record) when is_map(record) do
    allowed = ["ref", "kind", "status", "summary", "digest"]

    with true <- keys_within?(record, allowed),
         {:ok, ref} <- required_text(record["ref"], 256),
         {:ok, kind} <- enum_value(record["kind"], ["execution", "candidate", "review", "staging", "dependency"]),
         {:ok, status} <- required_text(record["status"], 128),
         {:ok, summary} <- required_text(record["summary"], 2_048),
         digest when is_binary(digest) <- record["digest"],
         true <- Regex.match?(~r/^[0-9a-f]{64}$/, digest) do
      {:ok, %{"ref" => ref, "kind" => kind, "status" => status, "summary" => summary, "digest" => digest}}
    else
      false -> {:error, :invalid_evidence}
      nil -> {:error, :invalid_evidence}
      {:error, reason} -> {:error, reason}
      _ -> {:error, :invalid_evidence}
    end
  end

  defp normalize_evidence_record(_), do: {:error, :invalid_evidence}

  defp text_list(values, max_items, max_bytes) when is_list(values) and length(values) <= max_items do
    values
    |> Enum.reduce_while({:ok, []}, fn value, {:ok, acc} ->
      case required_text(value, max_bytes) do
        {:ok, text} -> {:cont, {:ok, [text | acc]}}
        {:error, reason} -> {:halt, {:error, reason}}
      end
    end)
    |> case do
      {:ok, texts} -> {:ok, Enum.uniq(texts)}
      error -> error
    end
  end

  defp text_list(_, _, _), do: {:error, :invalid_context}

  defp enum_list(values, allowed, max_items) when is_list(values) and length(values) <= max_items do
    if Enum.all?(values, &(&1 in allowed)) and length(values) == length(Enum.uniq(values)) do
      {:ok, values}
    else
      {:error, :invalid_context}
    end
  end

  defp enum_list(_, _, _), do: {:error, :invalid_context}

  defp enum_value(value, allowed) do
    if value in allowed, do: {:ok, value}, else: {:error, :invalid_evidence}
  end

  defp required_text(value, max_bytes) when is_binary(value) do
    cond do
      not String.valid?(value) -> {:error, :invalid_context}
      String.trim(value) == "" -> {:error, :invalid_context}
      byte_size(String.trim(value)) > max_bytes -> {:error, :context_too_large}
      true -> {:ok, String.trim(value)}
    end
  end

  defp required_text(_, _), do: {:error, :invalid_context}

  defp optional_text(nil, _max_bytes), do: {:ok, nil}

  defp optional_text(value, max_bytes) when is_binary(value) do
    cond do
      not String.valid?(value) -> {:error, :invalid_context}
      byte_size(value) > max_bytes -> {:error, :context_too_large}
      true -> {:ok, value}
    end
  end

  defp optional_text(_, _), do: {:error, :invalid_context}

  defp timestamp(nil), do: {:ok, nil}
  defp timestamp(%DateTime{} = value), do: {:ok, DateTime.to_iso8601(value)}
  defp timestamp(_), do: {:error, :invalid_context}

  defp optional_timestamp(nil), do: {:ok, nil}
  defp optional_timestamp(%DateTime{} = value), do: {:ok, DateTime.to_iso8601(value)}

  defp optional_timestamp(value) when is_binary(value) do
    if String.trim(value) == "", do: {:error, :invalid_context}, else: optional_text(value, 128)
  end

  defp optional_timestamp(_), do: {:error, :invalid_context}

  defp blocker_value(blocker, key) when is_map(blocker), do: Map.get(blocker, key) || Map.get(blocker, Atom.to_string(key))
  defp blocker_value(_, _), do: nil

  defp keys_within?(map, allowed), do: Enum.all?(Map.keys(map), &(&1 in allowed))

  defp canonical_json(value) when is_map(value) do
    fields =
      value
      |> Enum.sort_by(fn {key, _value} -> key end)
      |> Enum.map_join(",", fn {key, item} -> Jason.encode!(key) <> ":" <> canonical_json(item) end)

    "{" <> fields <> "}"
  end

  defp canonical_json(value) when is_list(value), do: "[" <> Enum.map_join(value, ",", &canonical_json/1) <> "]"
  defp canonical_json(value), do: Jason.encode!(value)

  defp valid_context_shape?(context) do
    valid_text?(context["assignment_id"], 128) and valid_text?(context["policy_version"], 128) and
      valid_policy_shape?(context) and valid_linear_shape?(context["linear"]) and
      valid_execution_shape?(context["execution"]) and valid_evidence?(context["evidence"])
  end

  defp valid_policy_shape?(context) do
    valid_enum_list?(context["allowed_actions"], @actions, length(@actions)) and
      valid_unique_text_list?(context["allowed_roles"], @max_roles, 128) and context["allowed_roles"] != [] and
      valid_unique_text_list?(context["allowed_targets"], @max_targets, 128) and
      valid_unique_text_list?(context["allowed_scope"], @max_scope_items, 512) and context["allowed_scope"] != []
  end

  defp valid_linear_shape?(linear) when is_map(linear) do
    exact_fields?(linear, @linear_fields) and valid_linear_text?(linear) and
      valid_unique_text_list?(linear["labels"], 100, 128) and valid_blockers?(linear["blocked_by"]) and
      valid_comments?(linear["comments"])
  end

  defp valid_linear_shape?(_), do: false

  defp valid_linear_text?(linear) do
    Enum.all?(["id", "identifier", "title", "description", "state", "updated_at"], fn key ->
      if(key in ["title", "state"], do: valid_text?(linear[key], 2_048), else: valid_text_or_nil?(linear[key], @max_text_bytes))
    end)
  end

  defp valid_execution_shape?(execution) when is_map(execution) do
    exact_fields?(execution, @execution_fields) and
      valid_text_or_nil?(execution["execution_id"], 128) and
      valid_text_or_nil?(execution["agent_role"], 128) and
      valid_text_or_nil?(execution["status"], 128) and
      valid_text_or_nil?(execution["outcome"], 128) and
      valid_text_or_nil?(execution["summary"], 2_048) and
      valid_findings?(execution["findings"]) and valid_requests?(execution["requests"])
  end

  defp valid_execution_shape?(_), do: false

  defp valid_findings?(findings) when is_list(findings) and length(findings) <= 50 do
    Enum.all?(findings, fn finding ->
      is_map(finding) and exact_fields?(finding, @finding_fields) and
        valid_text?(finding["id"], 128) and finding["severity"] in ["low", "medium", "high", "critical"] and
        valid_text?(finding["summary"], 2_048) and valid_unique_text_list?(finding["evidence_refs"], 30, 256)
    end)
  end

  defp valid_findings?(_), do: false

  defp valid_requests?(requests) when is_list(requests) and length(requests) <= 20 do
    Enum.all?(requests, fn request ->
      is_map(request) and exact_fields?(request, @request_fields) and
        request["type"] in ["independent_review", "specialist_investigation", "clarification", "evidence_request"] and
        valid_text?(request["scope"], 512)
    end)
  end

  defp valid_requests?(_), do: false

  defp valid_blockers?(blockers) when is_list(blockers) and length(blockers) <= 100 do
    Enum.all?(blockers, fn blocker ->
      is_map(blocker) and exact_fields?(blocker, @blocker_fields) and
        valid_text_or_nil?(blocker["id"], 256) and valid_text_or_nil?(blocker["identifier"], 128) and
        valid_text_or_nil?(blocker["state"], 128)
    end)
  end

  defp valid_blockers?(_), do: false

  defp valid_comments?(comments) when is_list(comments) and length(comments) <= 8 do
    Enum.all?(comments, fn comment ->
      is_map(comment) and exact_fields?(comment, @comment_fields) and
        valid_text?(comment["body"], 2_048) and valid_text_or_nil?(comment["created_at"], 128) and
        valid_text_or_nil?(comment["user_id"], 256)
    end)
  end

  defp valid_comments?(_), do: false

  defp valid_evidence?(evidence) when is_list(evidence) and length(evidence) <= @max_evidence do
    Enum.all?(evidence, fn record ->
      is_map(record) and exact_fields?(record, @evidence_fields) and
        valid_text?(record["ref"], 256) and
        record["kind"] in ["execution", "candidate", "review", "staging", "dependency"] and
        valid_text?(record["status"], 128) and valid_text?(record["summary"], 2_048) and
        valid_digest?(record["digest"])
    end)
  end

  defp valid_evidence?(_), do: false

  defp valid_enum_list?(values, allowed, max) when is_list(values) and length(values) <= max,
    do: values != [] and length(values) == length(Enum.uniq(values)) and Enum.all?(values, &(&1 in allowed))

  defp valid_enum_list?(_, _, _), do: false

  defp valid_unique_text_list?(values, max_items, max_bytes)
       when is_list(values) and length(values) <= max_items do
    length(values) == length(Enum.uniq(values)) and Enum.all?(values, &valid_text?(&1, max_bytes))
  end

  defp valid_unique_text_list?(_, _, _), do: false

  defp valid_text?(value, max_bytes) when is_binary(value),
    do: String.valid?(value) and String.trim(value) != "" and byte_size(String.trim(value)) <= max_bytes

  defp valid_text?(_, _), do: false
  defp valid_text_or_nil?(nil, _max_bytes), do: true
  defp valid_text_or_nil?(value, max_bytes), do: valid_text?(value, max_bytes)

  defp digest_matches?(context, digest) do
    encoded = canonical_json(context)
    byte_size(encoded) <= @max_context_bytes and sha256(encoded) == digest
  end

  defp valid_digest?(digest), do: is_binary(digest) and Regex.match?(~r/^[0-9a-f]{64}$/, digest)

  defp exact_fields?(map, fields), do: map |> Map.keys() |> Enum.sort() == Enum.sort(fields)

  defp sha256(value), do: :crypto.hash(:sha256, value) |> Base.encode16(case: :lower)
end
