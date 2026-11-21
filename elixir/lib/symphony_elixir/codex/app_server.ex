defmodule SymphonyElixir.Codex.AppServer do
  @moduledoc """
  Minimal client for the Codex app-server JSON-RPC 2.0 stream over stdio.
  """

  require Logger
  alias SymphonyElixir.{Codex.DynamicTool, Config, PathSafety, SSH}

  @initialize_id 1
  @thread_start_id 2
  @turn_start_id 3
  @port_line_bytes 1_048_576
  @max_stream_log_bytes 1_000
  @planner_thread_sandbox "read-only"
  @planner_turn_sandbox_policy %{"type" => "readOnly", "networkAccess" => false}
  @type session :: %{
          port: port(),
          metadata: map(),
          approval_policy: String.t() | map(),
          auto_approve_requests: boolean(),
          thread_sandbox: String.t(),
          turn_sandbox_policy: map(),
          thread_id: String.t(),
          workspace: Path.t(),
          worker_host: String.t() | nil,
          dynamic_tool_binding: map(),
          mode: :agent | :planner,
          on_message: (map() -> term())
        }

  @spec run(Path.t(), String.t(), map(), keyword()) :: {:ok, map()} | {:error, term()}
  def run(workspace, prompt, issue, opts \\ []) do
    with {:ok, session} <- start_session(workspace, opts) do
      try do
        run_turn(session, prompt, issue, opts)
      after
        stop_session(session)
      end
    end
  end

  @spec start_session(Path.t(), keyword()) :: {:ok, session()} | {:error, term()}
  def start_session(workspace, opts \\ []) do
    worker_host = Keyword.get(opts, :worker_host)
    mode = Keyword.get(opts, :mode, :agent)
    codex_home = Keyword.get(opts, :codex_home)
    on_message = Keyword.get(opts, :on_message, &default_on_message/1)

    with :ok <- validate_mode(mode, worker_host),
         {:ok, expanded_workspace} <- validate_workspace_cwd(workspace, worker_host),
         :ok <- validate_mode_workspace(mode, expanded_workspace),
         {:ok, canonical_codex_home} <- validate_codex_home(mode, codex_home, expanded_workspace),
         dynamic_tool_binding = DynamicTool.bind(),
         tool_binding = tool_binding(mode, dynamic_tool_binding),
         {:ok, port} <- start_port(expanded_workspace, worker_host, tool_binding, mode, canonical_codex_home) do
      metadata = port_metadata(port, worker_host)

      with {:ok, session_policies} <- session_policies(expanded_workspace, worker_host, mode),
           {:ok, thread_id} <-
             do_start_session(
               port,
               expanded_workspace,
               session_policies,
               tool_binding,
               on_message,
               metadata
             ) do
        {:ok,
         %{
           port: port,
           metadata: metadata,
           approval_policy: session_policies.approval_policy,
           auto_approve_requests: session_policies.approval_policy == "never",
           thread_sandbox: session_policies.thread_sandbox,
           turn_sandbox_policy: session_policies.turn_sandbox_policy,
           thread_id: thread_id,
           workspace: expanded_workspace,
           worker_host: worker_host,
           dynamic_tool_binding: tool_binding,
           mode: mode,
           on_message: on_message
         }}
      else
        {:error, reason} ->
          stop_port(port)
          {:error, reason}
      end
    end
  end

  @spec run_turn(session(), String.t(), map(), keyword()) :: {:ok, map()} | {:error, term()}
  def run_turn(
        %{
          port: port,
          metadata: metadata,
          approval_policy: approval_policy,
          auto_approve_requests: auto_approve_requests,
          turn_sandbox_policy: turn_sandbox_policy,
          thread_id: thread_id,
          workspace: workspace,
          dynamic_tool_binding: dynamic_tool_binding,
          mode: mode,
          on_message: session_on_message
        },
        prompt,
        issue,
        opts \\ []
      ) do
    on_message = Keyword.get(opts, :on_message, session_on_message)

    tool_executor =
      if mode == :planner do
        tool_executor(:planner, dynamic_tool_binding, issue)
      else
        Keyword.get(opts, :tool_executor, tool_executor(:agent, dynamic_tool_binding, issue))
      end

    case start_turn(
           port,
           thread_id,
           prompt,
           %{
             issue: issue,
             workspace: workspace,
             approval_policy: approval_policy,
             turn_sandbox_policy: turn_sandbox_policy,
             output_schema: Keyword.get(opts, :output_schema)
           },
           on_message,
           metadata
         ) do
      {:ok, turn_id} ->
        session_id = "#{thread_id}-#{turn_id}"
        Logger.info("Codex session started for #{issue_context(issue)} session_id=#{session_id}")

        emit_message(
          on_message,
          :session_started,
          %{
            session_id: session_id,
            thread_id: thread_id,
            turn_id: turn_id
          },
          metadata
        )

        case await_turn_completion(port, on_message, tool_executor, auto_approve_requests, opts) do
          {:ok, result, token_total} ->
            Logger.info("Codex session completed for #{issue_context(issue)} session_id=#{session_id}")

            response = %{
              result: result,
              session_id: session_id,
              thread_id: thread_id,
              turn_id: turn_id
            }

            {:ok, if(is_integer(token_total), do: Map.put(response, :token_total, token_total), else: response)}

          {:error, reason} ->
            Logger.warning("Codex session ended with error for #{issue_context(issue)} session_id=#{session_id}: #{inspect(reason)}")

            emit_message(
              on_message,
              :turn_ended_with_error,
              %{
                session_id: session_id,
                reason: reason
              },
              metadata
            )

            {:error, reason}
        end

      {:error, reason} ->
        Logger.error("Codex session failed for #{issue_context(issue)}: #{inspect(reason)}")
        emit_message(on_message, :startup_failed, %{reason: reason}, metadata)
        {:error, reason}
    end
  end

  @spec stop_session(session()) :: :ok
  def stop_session(%{port: port}) when is_port(port) do
    stop_port(port)
  end

  defp validate_workspace_cwd(workspace, nil) when is_binary(workspace) do
    expanded_workspace = Path.expand(workspace)
    expanded_root = Config.local_workspace_root()
    expanded_root_prefix = expanded_root <> "/"

    with {:ok, canonical_workspace} <- PathSafety.canonicalize(expanded_workspace),
         {:ok, canonical_root} <- PathSafety.canonicalize(expanded_root) do
      canonical_root_prefix = canonical_root <> "/"

      cond do
        canonical_workspace == canonical_root ->
          {:error, {:invalid_workspace_cwd, :workspace_root, canonical_workspace}}

        String.starts_with?(canonical_workspace <> "/", canonical_root_prefix) ->
          {:ok, canonical_workspace}

        String.starts_with?(expanded_workspace <> "/", expanded_root_prefix) ->
          {:error, {:invalid_workspace_cwd, :symlink_escape, expanded_workspace, canonical_root}}

        true ->
          {:error, {:invalid_workspace_cwd, :outside_workspace_root, canonical_workspace, canonical_root}}
      end
    else
      {:error, {:path_canonicalize_failed, path, reason}} ->
        {:error, {:invalid_workspace_cwd, :path_unreadable, path, reason}}
    end
  end

  defp validate_workspace_cwd(workspace, worker_host)
       when is_binary(workspace) and is_binary(worker_host) do
    cond do
      String.trim(workspace) == "" ->
        {:error, {:invalid_workspace_cwd, :empty_remote_workspace, worker_host}}

      String.contains?(workspace, ["\n", "\r", <<0>>]) ->
        {:error, {:invalid_workspace_cwd, :invalid_remote_workspace, worker_host, workspace}}

      true ->
        {:ok, workspace}
    end
  end

  defp start_port(workspace, nil, dynamic_tool_binding, mode, codex_home) do
    executable = System.find_executable("bash")

    if is_nil(executable) do
      {:error, :bash_not_found}
    else
      port =
        Port.open(
          {:spawn_executable, String.to_charlist(executable)},
          [
            :binary,
            :exit_status,
            :stderr_to_stdout,
            args: local_launch_args(dynamic_tool_binding, mode),
            cd: String.to_charlist(workspace),
            env: local_port_env(dynamic_tool_binding, mode, codex_home),
            line: @port_line_bytes
          ]
        )

      {:ok, port}
    end
  end

  defp start_port(workspace, worker_host, dynamic_tool_binding, :agent, _codex_home)
       when is_binary(worker_host) do
    remote_command = remote_launch_command(workspace, dynamic_tool_binding)
    SSH.start_port(worker_host, remote_command, line: @port_line_bytes)
  end

  defp local_launch_command(dynamic_tool_binding, :agent) do
    [
      tracker_secret_unset_command(dynamic_tool_binding),
      "exec #{Config.settings!().codex.command}"
    ]
    |> Enum.reject(&is_nil/1)
    |> Enum.join(" && ")
  end

  defp local_launch_command(dynamic_tool_binding, :planner) do
    [
      tracker_secret_unset_command(dynamic_tool_binding),
      "exec #{Config.settings!().codex.command} --disable shell_tool --disable unified_exec --disable apps --disable browser_use --config 'mcp_servers={}'"
    ]
    |> Enum.reject(&is_nil/1)
    |> Enum.join(" && ")
  end

  defp local_launch_args(dynamic_tool_binding, :agent),
    do: [~c"-lc", String.to_charlist(local_launch_command(dynamic_tool_binding, :agent))]

  defp local_launch_args(dynamic_tool_binding, :planner),
    do: [~c"--noprofile", ~c"--norc", ~c"-c", String.to_charlist(local_launch_command(dynamic_tool_binding, :planner))]

  defp local_port_env(dynamic_tool_binding, :agent, codex_home),
    do: tracker_secret_port_env(dynamic_tool_binding) ++ codex_home_port_env(codex_home)

  defp local_port_env(_dynamic_tool_binding, :planner, codex_home) do
    allowed =
      %{
        "PATH" => System.get_env("PATH"),
        "HOME" => codex_home,
        "CODEX_HOME" => codex_home,
        "CODEX_BIN" => System.get_env("CODEX_BIN"),
        "LANG" => System.get_env("LANG"),
        "LC_ALL" => System.get_env("LC_ALL"),
        "TMPDIR" => System.get_env("TMPDIR")
      }
      |> Enum.reject(fn {_name, value} -> is_nil(value) end)
      |> Map.new()

    unset =
      System.get_env()
      |> Map.keys()
      |> Enum.reject(&Map.has_key?(allowed, &1))
      |> Enum.map(&{String.to_charlist(&1), false})

    set = Enum.map(allowed, fn {name, value} -> {String.to_charlist(name), String.to_charlist(value)} end)
    unset ++ set
  end

  defp remote_launch_command(workspace, dynamic_tool_binding) when is_binary(workspace) do
    [
      "cd #{shell_escape(workspace)}",
      tracker_secret_unset_command(dynamic_tool_binding),
      "exec #{Config.settings!().codex.command}"
    ]
    |> Enum.reject(&is_nil/1)
    |> Enum.join(" && ")
  end

  defp tracker_secret_port_env(dynamic_tool_binding) do
    dynamic_tool_binding.secret_environment_names
    |> valid_environment_names()
    |> Enum.map(fn name -> {String.to_charlist(name), false} end)
  end

  defp tracker_secret_unset_command(dynamic_tool_binding) do
    case dynamic_tool_binding.secret_environment_names |> valid_environment_names() do
      [] -> nil
      names -> "unset " <> Enum.join(names, " ")
    end
  end

  defp valid_environment_names(names) do
    Enum.filter(names, fn name ->
      is_binary(name) and String.match?(name, ~r/^[A-Za-z_][A-Za-z0-9_]*$/)
    end)
  end

  defp port_metadata(port, worker_host) when is_port(port) do
    base_metadata =
      case :erlang.port_info(port, :os_pid) do
        {:os_pid, os_pid} ->
          %{codex_app_server_pid: to_string(os_pid)}

        _ ->
          %{}
      end

    case worker_host do
      host when is_binary(host) -> Map.put(base_metadata, :worker_host, host)
      _ -> base_metadata
    end
  end

  defp send_initialize(port, on_message, metadata) do
    payload = %{
      "method" => "initialize",
      "id" => @initialize_id,
      "params" => %{
        "capabilities" => %{
          "experimentalApi" => true
        },
        "clientInfo" => %{
          "name" => "symphony-orchestrator",
          "title" => "Symphony Orchestrator",
          "version" => "0.1.0"
        }
      }
    }

    send_message(port, payload)

    with {:ok, _} <- await_response(port, @initialize_id, on_message, metadata) do
      send_message(port, %{"method" => "initialized", "params" => %{}})
      :ok
    end
  end

  defp session_policies(workspace, worker_host, :agent) when is_binary(worker_host) do
    Config.codex_runtime_settings(workspace, remote: true)
  end

  defp session_policies(workspace, nil, :agent), do: Config.codex_runtime_settings(workspace)

  defp session_policies(_workspace, nil, :planner) do
    {:ok,
     %{
       approval_policy: "on-request",
       thread_sandbox: @planner_thread_sandbox,
       turn_sandbox_policy: @planner_turn_sandbox_policy,
       ephemeral: true
     }}
  end

  defp validate_mode(:agent, _worker_host), do: :ok
  defp validate_mode(:planner, nil), do: :ok
  defp validate_mode(:planner, _worker_host), do: {:error, :planner_local_only}
  defp validate_mode(_mode, _worker_host), do: {:error, :invalid_session_mode}

  defp validate_mode_workspace(:agent, _workspace), do: :ok

  defp validate_mode_workspace(:planner, workspace) do
    case File.ls(workspace) do
      {:ok, []} -> :ok
      {:ok, _entries} -> {:error, :planner_workspace_not_empty}
      {:error, reason} -> {:error, {:planner_workspace_unreadable, reason}}
    end
  end

  defp validate_codex_home(:agent, _codex_home, _workspace), do: {:ok, nil}

  defp validate_codex_home(:planner, codex_home, workspace) when is_binary(codex_home) do
    expanded = Path.expand(codex_home)
    operator_codex_home = System.get_env("CODEX_HOME") || Path.join(System.user_home!(), ".codex")

    with {:ok, canonical} <- PathSafety.canonicalize(expanded),
         true <- canonical == expanded,
         true <- canonical != Path.expand(operator_codex_home),
         true <- not path_within?(canonical, workspace),
         {:ok, %File.Stat{type: :directory, mode: mode}} <- File.lstat(canonical),
         true <- Bitwise.band(mode, 0o077) == 0,
         {:ok, %File.Stat{type: :regular, mode: auth_mode}} <- File.lstat(Path.join(canonical, "auth.json")),
         true <- Bitwise.band(auth_mode, 0o077) == 0,
         :ok <- reject_codex_home_extension(canonical, "config.toml"),
         :ok <- reject_codex_home_extension(canonical, "plugins"),
         :ok <- reject_codex_home_extension(canonical, "skills"),
         :ok <- reject_codex_home_extension(canonical, "mcp") do
      {:ok, canonical}
    else
      false -> {:error, :unsafe_planner_codex_home}
      {:error, :enoent} -> {:error, :planner_codex_auth_missing}
      {:error, :unsafe_planner_codex_home} -> {:error, :unsafe_planner_codex_home}
      {:error, reason} -> {:error, {:unsafe_planner_codex_home, reason}}
      _ -> {:error, :unsafe_planner_codex_home}
    end
  end

  defp validate_codex_home(:planner, _codex_home, _workspace),
    do: {:error, :planner_codex_home_required}

  defp reject_codex_home_extension(codex_home, name) do
    case File.lstat(Path.join(codex_home, name)) do
      {:error, :enoent} -> :ok
      _ -> {:error, :unsafe_planner_codex_home}
    end
  end

  defp path_within?(path, parent) do
    path == parent or String.starts_with?(path, Path.expand(parent) <> "/")
  end

  defp tool_binding(:agent, binding), do: binding
  defp tool_binding(:planner, binding), do: Map.put(binding, :tool_specs, [])

  defp tool_executor(:agent, binding, issue) do
    fn tool, arguments -> DynamicTool.execute(tool, arguments, binding, issue: issue) end
  end

  defp tool_executor(:planner, _binding, _issue) do
    fn _tool, _arguments -> %{"success" => false, "output" => "Planner tools are disabled."} end
  end

  defp codex_home_port_env(nil), do: []
  defp codex_home_port_env(path), do: [{~c"CODEX_HOME", String.to_charlist(path)}]

  defp maybe_put_output_schema(params, nil), do: params

  defp maybe_put_output_schema(request, schema) when is_map(schema) do
    Map.update!(request, "params", &Map.put(&1, "outputSchema", schema))
  end

  defp do_start_session(port, workspace, session_policies, dynamic_tool_binding, on_message, metadata) do
    case send_initialize(port, on_message, metadata) do
      :ok -> start_thread(port, workspace, session_policies, dynamic_tool_binding, on_message, metadata)
      {:error, reason} -> {:error, reason}
    end
  end

  defp start_thread(
         port,
         workspace,
         %{approval_policy: approval_policy, thread_sandbox: thread_sandbox} = policies,
         dynamic_tool_binding,
         on_message,
         metadata
       ) do
    send_message(port, %{
      "method" => "thread/start",
      "id" => @thread_start_id,
      "params" => %{
        "approvalPolicy" => approval_policy,
        "sandbox" => thread_sandbox,
        "cwd" => workspace,
        "dynamicTools" => dynamic_tool_binding.tool_specs,
        "config" => %{"mcp_servers" => %{}},
        "ephemeral" => Map.get(policies, :ephemeral, false)
      }
    })

    case await_response(port, @thread_start_id, on_message, metadata) do
      {:ok, %{"thread" => thread_payload}} ->
        case thread_payload do
          %{"id" => thread_id} -> {:ok, thread_id}
          _ -> {:error, {:invalid_thread_payload, thread_payload}}
        end

      other ->
        other
    end
  end

  defp start_turn(
         port,
         thread_id,
         prompt,
         %{
           issue: issue,
           workspace: workspace,
           approval_policy: approval_policy,
           turn_sandbox_policy: turn_sandbox_policy,
           output_schema: output_schema
         },
         on_message,
         metadata
       ) do
    send_message(
      port,
      %{
        "method" => "turn/start",
        "id" => @turn_start_id,
        "params" => %{
          "threadId" => thread_id,
          "input" => [
            %{
              "type" => "text",
              "text" => prompt
            }
          ],
          "cwd" => workspace,
          "title" => "#{issue.identifier}: #{issue.title}",
          "approvalPolicy" => approval_policy,
          "sandboxPolicy" => turn_sandbox_policy
        }
      }
      |> maybe_put_output_schema(output_schema)
    )

    case await_response(port, @turn_start_id, on_message, metadata) do
      {:ok, %{"turn" => %{"id" => turn_id}}} -> {:ok, turn_id}
      other -> other
    end
  end

  defp await_turn_completion(port, on_message, tool_executor, auto_approve_requests, opts) do
    deadline =
      System.monotonic_time(:millisecond) +
        Keyword.get(opts, :turn_timeout_ms, Config.settings!().codex.turn_timeout_ms)

    Process.put({__MODULE__, :turn_tool_calls}, 0)
    Process.put({__MODULE__, :repeated_tool_results}, %{})

    Process.put(
      {__MODULE__, :turn_token_limit},
      Keyword.get(opts, :max_tokens_per_turn, Config.settings!().codex.max_tokens_per_turn)
    )

    try do
      case receive_loop(port, on_message, deadline, "", tool_executor, auto_approve_requests) do
        {:ok, result} -> {:ok, result, Process.get({__MODULE__, :turn_reported_tokens})}
        error -> error
      end
    after
      Process.delete({__MODULE__, :turn_tool_calls})
      Process.delete({__MODULE__, :repeated_tool_results})
      Process.delete({__MODULE__, :turn_reported_tokens})
      Process.delete({__MODULE__, :turn_token_limit})
    end
  end

  defp receive_loop(port, on_message, deadline, pending_line, tool_executor, auto_approve_requests) do
    remaining_ms = max(0, deadline - System.monotonic_time(:millisecond))

    if remaining_ms == 0 do
      {:error, :turn_timeout}
    else
      receive do
        {^port, {:data, {:eol, chunk}}} ->
          complete_line = pending_line <> to_string(chunk)

          handle_incoming(
            port,
            on_message,
            complete_line,
            deadline,
            tool_executor,
            auto_approve_requests
          )

        {^port, {:data, {:noeol, chunk}}} ->
          receive_loop(
            port,
            on_message,
            deadline,
            pending_line <> to_string(chunk),
            tool_executor,
            auto_approve_requests
          )

        {^port, {:exit_status, status}} ->
          {:error, {:port_exit, status}}
      after
        remaining_ms ->
          {:error, :turn_timeout}
      end
    end
  end

  defp handle_incoming(port, on_message, data, deadline, tool_executor, auto_approve_requests) do
    payload_string = to_string(data)

    case Jason.decode(payload_string) do
      {:ok, payload} ->
        handle_decoded_incoming(
          port,
          on_message,
          payload,
          payload_string,
          deadline,
          tool_executor,
          auto_approve_requests
        )

      {:error, _reason} ->
        handle_malformed_incoming(
          port,
          on_message,
          payload_string,
          deadline,
          tool_executor,
          auto_approve_requests
        )
    end
  end

  defp handle_decoded_incoming(port, on_message, %{"method" => "turn/completed"} = payload, payload_string, _deadline, _tool_executor, _auto_approve_requests) do
    case account_token_usage(payload) do
      :ok ->
        emit_turn_event(on_message, :turn_completed, payload, payload_string, port, payload)
        {:ok, :turn_completed}

      {:error, reason} ->
        {:error, reason}
    end
  end

  defp handle_decoded_incoming(port, on_message, %{"method" => method, "params" => params} = payload, payload_string, _deadline, _tool_executor, _auto_approve_requests)
       when method in ["turn/failed", "turn/cancelled"] do
    event = if method == "turn/failed", do: :turn_failed, else: :turn_cancelled
    emit_turn_event(on_message, event, payload, payload_string, port, params)
    {:error, {event, params}}
  end

  defp handle_decoded_incoming(
         port,
         on_message,
         %{"method" => method} = payload,
         payload_string,
         deadline,
         tool_executor,
         auto_approve_requests
       )
       when is_binary(method) do
    case {account_token_usage(payload), account_tool_call(method, payload)} do
      {:ok, :ok} ->
        handle_turn_method(
          port,
          on_message,
          payload,
          payload_string,
          method,
          deadline,
          tool_executor,
          auto_approve_requests
        )

      {{:error, reason}, _} ->
        {:error, reason}

      {_, {:error, reason}} ->
        {:error, reason}
    end
  end

  defp handle_decoded_incoming(
         port,
         on_message,
         payload,
         payload_string,
         deadline,
         tool_executor,
         auto_approve_requests
       ) do
    emit_message(
      on_message,
      :other_message,
      %{payload: payload, raw: payload_string},
      metadata_from_message(port, payload)
    )

    receive_loop(port, on_message, deadline, "", tool_executor, auto_approve_requests)
  end

  defp handle_malformed_incoming(
         port,
         on_message,
         payload_string,
         deadline,
         tool_executor,
         auto_approve_requests
       ) do
    log_non_json_stream_line(
      payload_string,
      "turn stream",
      stream_log_handler(on_message, "turn", metadata_from_message(port, %{}))
    )

    if protocol_message_candidate?(payload_string) do
      emit_message(
        on_message,
        :malformed,
        %{payload: payload_string, raw: payload_string},
        metadata_from_message(port, %{raw: payload_string})
      )
    end

    receive_loop(port, on_message, deadline, "", tool_executor, auto_approve_requests)
  end

  defp emit_turn_event(on_message, event, payload, payload_string, port, payload_details) do
    emit_message(
      on_message,
      event,
      %{
        payload: payload,
        raw: payload_string,
        details: payload_details
      },
      metadata_from_message(port, payload)
    )
  end

  defp handle_turn_method(
         port,
         on_message,
         payload,
         payload_string,
         method,
         deadline,
         tool_executor,
         auto_approve_requests
       ) do
    metadata = metadata_from_message(port, payload)

    case maybe_handle_approval_request(
           port,
           method,
           payload,
           payload_string,
           on_message,
           metadata,
           tool_executor,
           auto_approve_requests
         ) do
      :input_required ->
        emit_message(
          on_message,
          :turn_input_required,
          %{payload: payload, raw: payload_string},
          metadata
        )

        {:error, {:turn_input_required, payload}}

      :approved ->
        receive_loop(port, on_message, deadline, "", tool_executor, auto_approve_requests)

      {:tool_loop, tool_name} ->
        {:error, {:repeated_tool_call_result, tool_name}}

      :approval_required ->
        emit_message(
          on_message,
          :approval_required,
          %{payload: payload, raw: payload_string},
          metadata
        )

        {:error, {:approval_required, payload}}

      :unhandled ->
        if needs_input?(method, payload) do
          emit_message(
            on_message,
            :turn_input_required,
            %{payload: payload, raw: payload_string},
            metadata
          )

          {:error, {:turn_input_required, payload}}
        else
          emit_message(
            on_message,
            :notification,
            %{
              payload: payload,
              raw: payload_string
            },
            metadata
          )

          Logger.debug("Codex notification: #{inspect(method)}")
          receive_loop(port, on_message, deadline, "", tool_executor, auto_approve_requests)
        end
    end
  end

  defp maybe_handle_approval_request(
         port,
         "item/commandExecution/requestApproval",
         %{"id" => id} = payload,
         payload_string,
         on_message,
         metadata,
         _tool_executor,
         auto_approve_requests
       ) do
    approve_or_require(
      port,
      id,
      "acceptForSession",
      payload,
      payload_string,
      on_message,
      metadata,
      auto_approve_requests
    )
  end

  defp maybe_handle_approval_request(
         port,
         "item/tool/call",
         %{"id" => id, "params" => params} = payload,
         payload_string,
         on_message,
         metadata,
         tool_executor,
         _auto_approve_requests
       ) do
    tool_name = tool_call_name(params)
    arguments = tool_call_arguments(params)

    result =
      tool_name
      |> tool_executor.(arguments)
      |> normalize_dynamic_tool_result()

    send_message(port, %{
      "id" => id,
      "result" => result
    })

    repeated_result? = record_tool_result(tool_name, arguments, result)

    event =
      case result do
        %{"success" => true} -> :tool_call_completed
        _ when is_nil(tool_name) -> :unsupported_tool_call
        _ -> :tool_call_failed
      end

    emit_message(on_message, event, %{payload: payload, raw: payload_string}, metadata)

    if repeated_result?, do: {:tool_loop, tool_name}, else: :approved
  end

  defp maybe_handle_approval_request(
         port,
         "execCommandApproval",
         %{"id" => id} = payload,
         payload_string,
         on_message,
         metadata,
         _tool_executor,
         auto_approve_requests
       ) do
    approve_or_require(
      port,
      id,
      "approved_for_session",
      payload,
      payload_string,
      on_message,
      metadata,
      auto_approve_requests
    )
  end

  defp maybe_handle_approval_request(
         port,
         "applyPatchApproval",
         %{"id" => id} = payload,
         payload_string,
         on_message,
         metadata,
         _tool_executor,
         auto_approve_requests
       ) do
    approve_or_require(
      port,
      id,
      "approved_for_session",
      payload,
      payload_string,
      on_message,
      metadata,
      auto_approve_requests
    )
  end

  defp maybe_handle_approval_request(
         port,
         "item/fileChange/requestApproval",
         %{"id" => id} = payload,
         payload_string,
         on_message,
         metadata,
         _tool_executor,
         auto_approve_requests
       ) do
    approve_or_require(
      port,
      id,
      "acceptForSession",
      payload,
      payload_string,
      on_message,
      metadata,
      auto_approve_requests
    )
  end

  defp maybe_handle_approval_request(
         port,
         "item/tool/requestUserInput",
         %{"id" => id, "params" => params} = payload,
         payload_string,
         on_message,
         metadata,
         _tool_executor,
         auto_approve_requests
       ) do
    maybe_auto_answer_tool_request_user_input(
      port,
      id,
      params,
      payload,
      payload_string,
      on_message,
      metadata,
      auto_approve_requests
    )
  end

  defp maybe_handle_approval_request(
         _port,
         _method,
         _payload,
         _payload_string,
         _on_message,
         _metadata,
         _tool_executor,
         _auto_approve_requests
       ) do
    :unhandled
  end

  defp account_tool_call(method, payload) do
    params = Map.get(payload, "params", %{})

    tool_event? =
      method == "item/tool/call" or
        (method == "item/started" and get_in(params, ["item", "type"]) == "commandExecution")

    if tool_event? do
      count = Process.get({__MODULE__, :turn_tool_calls}, 0) + 1
      Process.put({__MODULE__, :turn_tool_calls}, count)
      limit = Config.settings!().codex.max_tool_calls_per_turn

      if count > limit do
        {:error, {:tool_call_limit_exceeded, limit}}
      else
        :ok
      end
    else
      :ok
    end
  end

  defp account_token_usage(payload) do
    limit = Process.get({__MODULE__, :turn_token_limit}, Config.settings!().codex.max_tokens_per_turn)
    reported = reported_total_tokens(payload)
    previous = Process.get({__MODULE__, :turn_reported_tokens}, 0)
    total = max(previous, reported || 0)
    Process.put({__MODULE__, :turn_reported_tokens}, total)

    if limit > 0 and total > limit do
      {:error, {:token_limit_exceeded, limit, total}}
    else
      :ok
    end
  end

  defp reported_total_tokens(payload) do
    usage =
      [
        get_in(payload, ["params", "tokenUsage", "total"]),
        get_in(payload, ["params", "msg", "payload", "info", "total_token_usage"]),
        get_in(payload, ["params", "msg", "info", "total_token_usage"]),
        get_in(payload, ["params", "usage"]),
        Map.get(payload, "usage")
      ]
      |> Enum.find_value(& &1)

    cond do
      is_integer(usage) ->
        usage

      is_map(usage) ->
        Map.get(usage, "total_tokens") || Map.get(usage, "totalTokens") || Map.get(usage, "total")

      true ->
        nil
    end
  end

  defp record_tool_result(tool_name, arguments, result) do
    fingerprint =
      :crypto.hash(:sha256, Jason.encode!([tool_name, arguments, result]))

    seen = Process.get({__MODULE__, :repeated_tool_results}, %{})
    count = Map.get(seen, fingerprint, 0) + 1
    Process.put({__MODULE__, :repeated_tool_results}, Map.put(seen, fingerprint, count))
    count >= 3
  end

  defp normalize_dynamic_tool_result(%{"success" => success} = result) when is_boolean(success) do
    output =
      case Map.get(result, "output") do
        existing_output when is_binary(existing_output) -> existing_output
        _ -> dynamic_tool_output(result)
      end

    content_items =
      case Map.get(result, "contentItems") do
        existing_items when is_list(existing_items) -> existing_items
        _ -> dynamic_tool_content_items(output)
      end

    result
    |> Map.put("output", output)
    |> Map.put("contentItems", content_items)
  end

  defp normalize_dynamic_tool_result(result) do
    %{
      "success" => false,
      "output" => inspect(result),
      "contentItems" => dynamic_tool_content_items(inspect(result))
    }
  end

  defp dynamic_tool_output(%{"contentItems" => [%{"text" => text} | _]}) when is_binary(text), do: text
  defp dynamic_tool_output(result), do: Jason.encode!(result, pretty: true)

  defp dynamic_tool_content_items(output) when is_binary(output) do
    [
      %{
        "type" => "inputText",
        "text" => output
      }
    ]
  end

  defp approve_or_require(
         port,
         id,
         decision,
         payload,
         payload_string,
         on_message,
         metadata,
         true
       ) do
    send_message(port, %{"id" => id, "result" => %{"decision" => decision}})

    emit_message(
      on_message,
      :approval_auto_approved,
      %{payload: payload, raw: payload_string, decision: decision},
      metadata
    )

    :approved
  end

  defp approve_or_require(
         _port,
         _id,
         _decision,
         _payload,
         _payload_string,
         _on_message,
         _metadata,
         false
       ) do
    :approval_required
  end

  defp maybe_auto_answer_tool_request_user_input(
         port,
         id,
         params,
         payload,
         payload_string,
         on_message,
         metadata,
         true
       ) do
    case tool_request_user_input_approval_answers(params) do
      {:ok, answers, decision} ->
        send_message(port, %{"id" => id, "result" => %{"answers" => answers}})

        emit_message(
          on_message,
          :approval_auto_approved,
          %{payload: payload, raw: payload_string, decision: decision},
          metadata
        )

        :approved

      :error ->
        :input_required
    end
  end

  defp maybe_auto_answer_tool_request_user_input(
         _port,
         _id,
         _params,
         _payload,
         _payload_string,
         _on_message,
         _metadata,
         false
       ),
       do: :input_required

  defp tool_request_user_input_approval_answers(%{"questions" => questions}) when is_list(questions) do
    answers =
      Enum.reduce_while(questions, %{}, fn question, acc ->
        case tool_request_user_input_approval_answer(question) do
          {:ok, question_id, answer_label} ->
            {:cont, Map.put(acc, question_id, %{"answers" => [answer_label]})}

          :error ->
            {:halt, :error}
        end
      end)

    case answers do
      :error -> :error
      answer_map when map_size(answer_map) > 0 -> {:ok, answer_map, "Approve this Session"}
      _ -> :error
    end
  end

  defp tool_request_user_input_approval_answers(_params), do: :error

  defp tool_request_user_input_approval_answer(%{"id" => question_id, "options" => options})
       when is_binary(question_id) and is_list(options) do
    if String.starts_with?(question_id, "mcp_tool_call_approval_") do
      case tool_request_user_input_approval_option_label(options) do
        nil -> :error
        answer_label -> {:ok, question_id, answer_label}
      end
    else
      :error
    end
  end

  defp tool_request_user_input_approval_answer(_question), do: :error

  defp tool_request_user_input_approval_option_label(options) do
    options
    |> Enum.map(&tool_request_user_input_option_label/1)
    |> Enum.reject(&is_nil/1)
    |> case do
      labels ->
        Enum.find(labels, &(&1 == "Approve this Session")) ||
          Enum.find(labels, &(&1 == "Approve Once")) ||
          Enum.find(labels, &approval_option_label?/1)
    end
  end

  defp tool_request_user_input_option_label(%{"label" => label}) when is_binary(label), do: label
  defp tool_request_user_input_option_label(_option), do: nil

  defp approval_option_label?(label) when is_binary(label) do
    normalized_label =
      label
      |> String.trim()
      |> String.downcase()

    String.starts_with?(normalized_label, "approve") or String.starts_with?(normalized_label, "allow")
  end

  defp await_response(port, request_id, on_message, metadata) do
    with_timeout_response(
      port,
      request_id,
      Config.settings!().codex.read_timeout_ms,
      "",
      on_message,
      metadata
    )
  end

  defp with_timeout_response(port, request_id, timeout_ms, pending_line, on_message, metadata) do
    receive do
      {^port, {:data, {:eol, chunk}}} ->
        complete_line = pending_line <> to_string(chunk)
        handle_response(port, request_id, complete_line, timeout_ms, on_message, metadata)

      {^port, {:data, {:noeol, chunk}}} ->
        with_timeout_response(
          port,
          request_id,
          timeout_ms,
          pending_line <> to_string(chunk),
          on_message,
          metadata
        )

      {^port, {:exit_status, status}} ->
        {:error, {:port_exit, status}}
    after
      timeout_ms ->
        {:error, :response_timeout}
    end
  end

  defp handle_response(port, request_id, data, timeout_ms, on_message, metadata) do
    payload = to_string(data)

    case Jason.decode(payload) do
      {:ok, %{"id" => ^request_id, "error" => error}} ->
        {:error, {:response_error, error}}

      {:ok, %{"id" => ^request_id, "result" => result}} ->
        {:ok, result}

      {:ok, %{"id" => ^request_id} = response_payload} ->
        {:error, {:response_error, response_payload}}

      {:ok, %{} = other} ->
        Logger.debug("Ignoring message while waiting for response: #{inspect(other)}")
        with_timeout_response(port, request_id, timeout_ms, "", on_message, metadata)

      {:error, _} ->
        log_non_json_stream_line(
          payload,
          "response stream",
          stream_log_handler(on_message, "response", metadata)
        )

        with_timeout_response(port, request_id, timeout_ms, "", on_message, metadata)
    end
  end

  defp stream_log_handler(on_message, stream, metadata) do
    fn text ->
      emit_message(on_message, :stream_log, %{message: text, stream: stream}, metadata)
    end
  end

  defp log_non_json_stream_line(data, stream_label, on_log) do
    text =
      data
      |> to_string()
      |> String.trim()
      |> String.slice(0, @max_stream_log_bytes)

    if text != "" do
      if String.match?(text, ~r/\b(error|warn|warning|failed|fatal|panic|exception)\b/i) do
        on_log.(text)
        Logger.warning("Codex #{stream_label} output: #{text}")
      else
        Logger.debug("Codex #{stream_label} output: #{text}")
      end
    end
  end

  defp protocol_message_candidate?(data) do
    data
    |> to_string()
    |> String.trim_leading()
    |> String.starts_with?("{")
  end

  defp issue_context(%{id: issue_id, identifier: identifier}) do
    "issue_id=#{issue_id} issue_identifier=#{identifier}"
  end

  defp stop_port(port) when is_port(port) do
    case :erlang.port_info(port) do
      :undefined ->
        :ok

      _ ->
        try do
          Port.close(port)
          :ok
        rescue
          ArgumentError ->
            :ok
        end
    end
  end

  defp emit_message(on_message, event, details, metadata) when is_function(on_message, 1) do
    message = metadata |> Map.merge(details) |> Map.put(:event, event) |> Map.put(:timestamp, DateTime.utc_now())
    on_message.(message)
  end

  defp metadata_from_message(port, payload) do
    port |> port_metadata(nil) |> maybe_set_usage(payload)
  end

  defp maybe_set_usage(metadata, payload) when is_map(payload) do
    usage = Map.get(payload, "usage") || Map.get(payload, :usage)

    if is_map(usage) do
      Map.put(metadata, :usage, usage)
    else
      metadata
    end
  end

  defp maybe_set_usage(metadata, _payload), do: metadata

  defp shell_escape(value) when is_binary(value) do
    "'" <> String.replace(value, "'", "'\"'\"'") <> "'"
  end

  defp default_on_message(_message), do: :ok

  defp tool_call_name(params) when is_map(params) do
    case Map.get(params, "tool") || Map.get(params, :tool) || Map.get(params, "name") || Map.get(params, :name) do
      name when is_binary(name) ->
        case String.trim(name) do
          "" -> nil
          trimmed -> trimmed
        end

      _ ->
        nil
    end
  end

  defp tool_call_name(_params), do: nil

  defp tool_call_arguments(params) when is_map(params) do
    Map.get(params, "arguments") || Map.get(params, :arguments) || %{}
  end

  defp tool_call_arguments(_params), do: %{}

  defp send_message(port, message) do
    line = Jason.encode!(message) <> "\n"
    Port.command(port, line)
  end

  defp needs_input?("mcpServer/elicitation/request", payload) when is_map(payload), do: true

  defp needs_input?(method, payload)
       when is_binary(method) and is_map(payload) do
    String.starts_with?(method, "turn/") && input_required_method?(method, payload)
  end

  defp needs_input?(_method, _payload), do: false

  defp input_required_method?(method, payload) when is_binary(method) do
    method in [
      "turn/input_required",
      "turn/needs_input",
      "turn/need_input",
      "turn/request_input",
      "turn/request_response",
      "turn/provide_input",
      "turn/approval_required"
    ] || request_payload_requires_input?(payload)
  end

  defp request_payload_requires_input?(payload) do
    params = Map.get(payload, "params")
    needs_input_field?(payload) || needs_input_field?(params)
  end

  defp needs_input_field?(payload) when is_map(payload) do
    Map.get(payload, "requiresInput") == true or
      Map.get(payload, "needsInput") == true or
      Map.get(payload, "input_required") == true or
      Map.get(payload, "inputRequired") == true or
      Map.get(payload, "type") == "input_required" or
      Map.get(payload, "type") == "needs_input"
  end

  defp needs_input_field?(_payload), do: false
end
