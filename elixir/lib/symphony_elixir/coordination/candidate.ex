defmodule SymphonyElixir.Coordination.Candidate do
  @moduledoc "Host-side verification of an agent-claimed candidate in its isolated JJ workspace."

  alias SymphonyElixir.{Config, PathSafety}

  @object_id ~r/^[0-9a-f]{40}$/
  @issue_name ~r/^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/

  @spec verify(map(), Path.t()) :: {:ok, map()} | {:error, atom() | term()}
  def verify(%{"commit" => commit, "tree" => tree, "base_commit" => base}, workspace)
      when is_binary(workspace) do
    root = Config.settings!().workspace.root

    with :ok <- validate_ids(commit, tree, base),
         {:ok, canonical_root} <- PathSafety.canonicalize(root),
         {:ok, canonical_workspace} <- PathSafety.canonicalize(workspace),
         true <- inside_root?(canonical_workspace, canonical_root),
         :ok <- validate_jj_workspace(canonical_workspace),
         {:ok, issue_name} <- issue_name(canonical_workspace),
         {:ok, candidate_commit} <- resolve_jj(canonical_workspace, "symphony/#{issue_name}"),
         true <- candidate_commit == commit,
         {:ok, pinned_base} <- resolve_jj(canonical_workspace, "symphony-base"),
         :ok <- validate_base(canonical_workspace, base, pinned_base, commit),
         {:ok, git_root} <- jj(canonical_workspace, ["git", "root"]),
         {:ok, canonical_git_root} <- PathSafety.canonicalize(git_root),
         true <- inside_root?(canonical_git_root, canonical_workspace),
         {:ok, actual_tree} <- git_tree(canonical_git_root, commit),
         true <- actual_tree == tree,
         :ok <- validate_conflict_free(canonical_workspace, commit),
         :ok <- validate_clean_workspace(canonical_workspace) do
      {:ok,
       %{
         "status" => "independently_reproduced",
         "commit" => candidate_commit,
         "tree" => actual_tree,
         "base_commit" => pinned_base,
         "workspace_digest" => digest(canonical_workspace)
       }}
    else
      false -> {:error, :candidate_mismatch}
      {:error, reason} -> {:error, reason}
    end
  end

  def verify(_candidate, _workspace), do: {:error, :invalid_candidate}

  defp validate_ids(commit, tree, base) do
    if Enum.all?([commit, tree, base], &valid_object_id?/1), do: :ok, else: {:error, :invalid_candidate}
  end

  defp validate_jj_workspace(workspace) do
    repo_path = Path.join(workspace, ".jj/repo")

    with {:ok, %File.Stat{type: :directory}} <- File.lstat(repo_path),
         {:ok, root} <- jj(workspace, ["root"]),
         true <- Path.expand(root) == workspace,
         {:ok, remotes} <- jj(workspace, ["git", "remote", "list"]),
         true <- String.trim(remotes) == "" do
      :ok
    else
      false -> {:error, :candidate_mismatch}
      {:error, :enoent} -> {:error, :candidate_jj_check_failed}
      {:error, reason} -> {:error, reason}
      _ -> {:error, :candidate_jj_check_failed}
    end
  end

  defp issue_name(workspace) do
    name = Path.basename(workspace)
    if Regex.match?(@issue_name, name), do: {:ok, name}, else: {:error, :candidate_mismatch}
  end

  defp resolve_jj(workspace, revision) do
    case jj(workspace, ["log", "--no-graph", "-r", revision, "-T", "commit_id"]) do
      {:ok, commit} ->
        if valid_object_id?(commit), do: {:ok, commit}, else: {:error, :candidate_jj_check_failed}

      error ->
        error
    end
  end

  defp validate_base(workspace, claimed_base, pinned_base, commit) do
    if claimed_base != pinned_base do
      {:error, :candidate_base_mismatch}
    else
      case jj(workspace, ["log", "--no-graph", "-r", "(#{pinned_base}) & ::(#{commit})", "-T", "commit_id"]) do
        {:ok, ^pinned_base} -> :ok
        {:ok, _other} -> {:error, :candidate_base_mismatch}
        error -> error
      end
    end
  end

  defp validate_conflict_free(workspace, commit) do
    case jj(workspace, ["log", "--no-graph", "-r", "conflicts() & (#{commit})", "-T", "commit_id"]) do
      {:ok, ""} -> :ok
      {:ok, _conflict} -> {:error, :candidate_mismatch}
      error -> error
    end
  end

  defp validate_clean_workspace(workspace) do
    case jj_current(workspace, ["diff", "--summary", "-r", "@"]) do
      {:ok, ""} -> :ok
      {:ok, _changes} -> {:error, :candidate_mismatch}
      error -> error
    end
  end

  defp git_tree(git_root, commit) do
    case System.cmd("git", ["--git-dir", git_root, "rev-parse", "--verify", "#{commit}^{tree}"], stderr_to_stdout: true) do
      {tree, 0} -> {:ok, String.trim(tree)}
      {_output, _status} -> {:error, :candidate_git_check_failed}
    end
  rescue
    _error -> {:error, :candidate_git_check_failed}
  end

  defp jj(workspace, args) do
    run_jj(workspace, ["--ignore-working-copy"] ++ args)
  end

  defp jj_current(workspace, args), do: run_jj(workspace, args)

  defp run_jj(workspace, args) do
    case System.cmd("jj", ["-R", workspace] ++ args, stderr_to_stdout: true) do
      {output, 0} -> {:ok, String.trim(output)}
      {_output, _status} -> {:error, :candidate_jj_check_failed}
    end
  rescue
    _error -> {:error, :candidate_jj_check_failed}
  end

  defp inside_root?(path, root), do: path == root or String.starts_with?(path, root <> "/")
  defp valid_object_id?(value), do: is_binary(value) and Regex.match?(@object_id, value)
  defp digest(value), do: :crypto.hash(:sha256, value) |> Base.encode16(case: :lower)
end
