defmodule SymphonyElixir.CoordinationCandidateTest do
  use SymphonyElixir.TestSupport

  alias SymphonyElixir.Coordination.Candidate

  test "candidate verifier binds a clean JJ workspace bookmark, tree, pinned base, and workspace" do
    root = Path.join(System.tmp_dir!(), "symphony-candidate-#{System.unique_integer([:positive])}")
    repo = Path.join(root, "workspaces/PRO-TEST")
    jj_home = Path.join(root, "jj-home")
    previous_home = System.get_env("HOME")

    try do
      File.mkdir_p!(Path.dirname(repo))
      File.mkdir_p!(jj_home)
      System.put_env("HOME", jj_home)
      init_repo!(repo)
      base = commit_file!(repo, "base\n", "base")
      jj!(repo, ["bookmark", "create", "symphony-base", "--revision", base])
      commit = commit_file!(repo, "candidate\n", "candidate")
      jj!(repo, ["bookmark", "create", "symphony/PRO-TEST", "--revision", commit])
      tree = git_tree!(repo, commit)

      write_workflow_file!(Workflow.workflow_file_path(), workspace_root: Path.join(root, "workspaces"))

      assert {:ok, evidence} =
               Candidate.verify(%{"commit" => commit, "tree" => tree, "base_commit" => base}, repo)

      assert evidence["status"] == "independently_reproduced"
      assert evidence["commit"] == commit
      assert evidence["tree"] == tree
      assert evidence["base_commit"] == base

      File.write!(Path.join(repo, "dirty.txt"), "uncommitted")

      assert {:error, :candidate_mismatch} =
               Candidate.verify(%{"commit" => commit, "tree" => tree, "base_commit" => base}, repo)
    after
      SymphonyElixir.TestSupport.restore_env("HOME", previous_home)
      File.rm_rf(root)
    end
  end

  test "candidate verifier rejects claimed identities that do not match pinned JJ refs" do
    root = Path.join(System.tmp_dir!(), "symphony-candidate-mismatch-#{System.unique_integer([:positive])}")
    repo = Path.join(root, "workspaces/PRO-TEST")
    outside = Path.join(root, "outside")
    jj_home = Path.join(root, "jj-home")
    previous_home = System.get_env("HOME")

    try do
      File.mkdir_p!(Path.dirname(repo))
      File.mkdir_p!(jj_home)
      System.put_env("HOME", jj_home)
      init_repo!(repo)
      base = commit_file!(repo, "base\n", "base")
      jj!(repo, ["bookmark", "create", "symphony-base", "--revision", base])
      commit = commit_file!(repo, "candidate\n", "candidate")
      jj!(repo, ["bookmark", "create", "symphony/PRO-TEST", "--revision", commit])
      tree = git_tree!(repo, commit)
      init_repo!(outside)
      unrelated_base = commit_file!(outside, "unrelated\n", "unrelated base")

      write_workflow_file!(Workflow.workflow_file_path(), workspace_root: Path.join(root, "workspaces"))

      assert {:error, :candidate_mismatch} =
               Candidate.verify(%{"commit" => String.duplicate("0", 40), "tree" => tree, "base_commit" => base}, repo)

      assert {:error, :candidate_mismatch} =
               Candidate.verify(%{"commit" => commit, "tree" => String.duplicate("0", 40), "base_commit" => base}, repo)

      assert {:error, :candidate_base_mismatch} =
               Candidate.verify(%{"commit" => commit, "tree" => tree, "base_commit" => unrelated_base}, repo)

      assert {:error, :candidate_mismatch} =
               Candidate.verify(%{"commit" => commit, "tree" => tree, "base_commit" => base}, outside)

      assert {:error, :invalid_candidate} = Candidate.verify(%{}, repo)

      previous_path = System.get_env("PATH")

      try do
        System.put_env("PATH", "")

        assert {:error, :candidate_jj_check_failed} =
                 Candidate.verify(%{"commit" => commit, "tree" => tree, "base_commit" => base}, repo)
      after
        SymphonyElixir.TestSupport.restore_env("PATH", previous_path)
      end
    after
      SymphonyElixir.TestSupport.restore_env("HOME", previous_home)
      File.rm_rf(root)
    end
  end

  test "candidate verifier fails closed when JJ metadata or commands are inconsistent" do
    root = Path.join(System.tmp_dir!(), "symphony-candidate-errors-#{System.unique_integer([:positive])}")
    repo = Path.join(root, "workspaces/PRO-ERR")
    jj_home = Path.join(root, "jj-home")
    bin = Path.join(root, "bin")
    previous_home = System.get_env("HOME")
    previous_path = System.get_env("PATH")

    try do
      File.mkdir_p!(Path.dirname(repo))
      File.mkdir_p!(jj_home)
      Process.put(:candidate_test_real_jj, System.find_executable("jj"))
      System.put_env("HOME", jj_home)
      init_repo!(repo)
      base = commit_file!(repo, "base\n", "base")
      jj!(repo, ["bookmark", "create", "symphony-base", "--revision", base])
      commit = commit_file!(repo, "candidate\n", "candidate")
      jj!(repo, ["bookmark", "create", "symphony/PRO-ERR", "--revision", commit])
      tree = git_tree!(repo, commit)
      write_workflow_file!(Workflow.workflow_file_path(), workspace_root: Path.join(root, "workspaces"))

      missing = Path.join(root, "workspaces/PRO-MISSING")
      File.mkdir_p!(missing)
      assert {:error, :candidate_jj_check_failed} = Candidate.verify(candidate(commit, tree, base), missing)

      malformed = Path.join(root, "workspaces/PRO-MALFORMED")
      File.mkdir_p!(Path.join(malformed, ".jj"))
      File.write!(Path.join(malformed, ".jj/repo"), "not a repository")
      assert {:error, :candidate_jj_check_failed} = Candidate.verify(candidate(commit, tree, base), malformed)

      assert_with_jj_override(bin, "root", "echo /tmp/wrong-root")
      assert {:error, :candidate_mismatch} = Candidate.verify(candidate(commit, tree, base), repo)

      assert_with_jj_override(bin, "symphony/PRO-ERR", "exit 1")
      assert {:error, :candidate_jj_check_failed} = Candidate.verify(candidate(commit, tree, base), repo)

      future = commit_file!(repo, "future\n", "future")
      jj!(repo, ["bookmark", "set", "symphony-base", "--revision", future])
      assert {:error, :candidate_jj_check_failed} = Candidate.verify(candidate(commit, tree, future), repo)
      jj!(repo, ["bookmark", "set", "symphony-base", "--revision", base, "--allow-backwards"])

      assert_with_jj_override(bin, " & ::", "echo #{commit}")
      assert {:error, :candidate_base_mismatch} = Candidate.verify(candidate(commit, tree, base), repo)

      assert_with_jj_override(bin, " & ::", "exit 1")
      assert {:error, :candidate_jj_check_failed} = Candidate.verify(candidate(commit, tree, base), repo)

      assert_with_jj_override(bin, "conflicts() &", "echo conflict")
      assert {:error, :candidate_mismatch} = Candidate.verify(candidate(commit, tree, base), repo)

      assert_with_jj_override(bin, "conflicts() &", "exit 1")
      assert {:error, :candidate_jj_check_failed} = Candidate.verify(candidate(commit, tree, base), repo)

      assert_with_jj_override(bin, "--summary", "exit 1")
      assert {:error, :candidate_jj_check_failed} = Candidate.verify(candidate(commit, tree, base), repo)

      assert_with_command_override(bin, "git", "exit 1")
      assert {:error, :candidate_git_check_failed} = Candidate.verify(candidate(commit, tree, base), repo)

      File.rm!(Path.join(bin, "git"))
      install_command!(bin, "jj", successful_jj_script(repo, commit, base))
      System.put_env("PATH", bin)
      assert {:error, :candidate_git_check_failed} = Candidate.verify(candidate(commit, tree, base), repo)

      assert_with_command_override(bin, "jj", "exit 1")
      assert {:error, :candidate_jj_check_failed} = Candidate.verify(candidate(commit, tree, base), repo)
    after
      SymphonyElixir.TestSupport.restore_env("HOME", previous_home)
      SymphonyElixir.TestSupport.restore_env("PATH", previous_path)
      File.rm_rf(root)
    end
  end

  defp init_repo!(repo) do
    {output, 0} = System.cmd("jj", ["git", "init", "--no-colocate", repo], stderr_to_stdout: true)
    String.trim(output)
  end

  defp commit_file!(repo, contents, message) do
    File.write!(Path.join(repo, "file.txt"), contents)
    jj!(repo, ["commit", "-m", message])
    jj!(repo, ["log", "--no-graph", "-r", "@-", "-T", "commit_id"])
  end

  defp git_tree!(repo, commit) do
    git_root = jj!(repo, ["git", "root"])
    {tree, 0} = System.cmd("git", ["--git-dir", git_root, "rev-parse", "--verify", "#{commit}^{tree}"])
    String.trim(tree)
  end

  defp jj!(repo, args) do
    {output, 0} = System.cmd("jj", ["-R", repo] ++ args, stderr_to_stdout: true)
    String.trim(output)
  end

  defp candidate(commit, tree, base), do: %{"commit" => commit, "tree" => tree, "base_commit" => base}

  defp assert_with_jj_override(bin, needle, behavior) do
    real_jj = Process.get(:candidate_test_real_jj)

    script = """
    #!/bin/sh
    for arg in \"$@\"; do
      case \"$arg\" in
        *\"#{needle}\"*) #{behavior} ;;
      esac
    done
    exec #{real_jj} \"$@\"
    """

    install_command!(bin, "jj", script)
    System.put_env("PATH", bin <> ":" <> System.fetch_env!("PATH"))
  end

  defp assert_with_command_override(bin, name, behavior) do
    install_command!(bin, name, "#!/bin/sh\n#{behavior}\n")
    System.put_env("PATH", bin <> ":" <> System.fetch_env!("PATH"))
  end

  defp install_command!(bin, name, contents) do
    File.mkdir_p!(bin)
    path = Path.join(bin, name)
    File.write!(path, contents)
    File.chmod!(path, 0o755)
  end

  defp successful_jj_script(repo, commit, base) do
    """
    #!/bin/sh
    case \" $* \" in
      *\" remote list \"*) exit 0 ;;
      *\" git root \"*) printf '%s\\n' #{repo}; exit 0 ;;
      *\" root \"*) printf '%s\\n' #{repo}; exit 0 ;;
      *\" symphony/PRO-ERR \"*) printf '%s\\n' #{commit}; exit 0 ;;
      *\" symphony-base \"*) printf '%s\\n' #{base}; exit 0 ;;
      *\" (#{base}) & ::(#{commit}) \"*) printf '%s\\n' #{base}; exit 0 ;;
      *\" conflicts() & \"*) exit 0 ;;
      *\" --summary \"*) exit 0 ;;
      *) exit 1 ;;
    esac
    """
  end
end
