---
tracker:
  kind: linear
  provider:
    project_slug: "your-linear-project-slug"
    api_key: $LINEAR_API_KEY
  active_states:
    - Todo
    - In Progress
  terminal_states:
    - Done
    - Canceled
workspace:
  root: ~/code/symphony-workspaces
hooks:
  after_create: |
    git clone https://github.com/your-org/your-repository.git .
agent:
  max_concurrent_agents: 2
  max_turns: 10
coordination:
  enabled: false
  allow_coding_delegation: false
  role: coding
  accept_delegations: false
  delegation_targets: []
  planner_workspace: $SYMPHONY_COORDINATION_WORKSPACE
  planner_codex_home: $SYMPHONY_COORDINATION_CODEX_HOME
  state_root: $SYMPHONY_COORDINATION_STATE_ROOT
  review_states:
    - In Review
  review_required_labels:
    - symphony-pilot-review
  max_decisions_per_assignment: 12
  max_consecutive_no_progress: 2
  max_review_cycles: 3
  max_agent_executions: 12
  max_tokens_per_decision: 8000
  max_concurrent_decisions: 2
  max_active_age_ms: 86400000
codex:
  command: codex app-server
  approval_policy: never
  turn_timeout_ms: 900000
  max_tool_calls_per_turn: 40
  max_tokens_per_turn: 50000
  thread_sandbox: workspace-write
  turn_sandbox_policy:
    type: workspaceWrite
    networkAccess: false
---

Work on issue {{ issue.identifier }}: {{ issue.title }}

{{ issue.description }}

Follow the repository's contribution instructions. Run the relevant checks and report what changed,
what you verified, and any remaining limitations.
