# Symphony

Symphony turns project work into isolated, autonomous implementation runs, allowing teams to manage
work instead of supervising coding agents.

[![Symphony demo video preview](.github/media/symphony-demo-poster.jpg)](https://player.vimeo.com/video/1186371009?h=5626e4b899)

_In this [demo video](https://player.vimeo.com/video/1186371009?h=5626e4b899), Symphony monitors a Linear board for work and spawns agents to handle the tasks. The agents complete the tasks and provide proof of work: CI status, PR review feedback, complexity analysis, and walkthrough videos. When accepted, the agents land the PR safely. Engineers do not need to supervise Codex; they can manage the work at a higher level._

> [!WARNING]
> Symphony is a low-key engineering preview for testing in trusted environments.

## Running Symphony

### Requirements

Symphony works best in codebases that have adopted
[harness engineering](https://openai.com/index/harness-engineering/). Symphony is the next step --
moving from managing coding agents to managing work that needs to get done.

### Option 1. Make your own

Tell your favorite coding agent to build Symphony in a programming language of your choice:

> Implement Symphony according to the following spec:
> https://github.com/openai/symphony/blob/main/SPEC.md

### Option 2. Use our experimental reference implementation

Check out [elixir/README.md](elixir/README.md) for instructions on how to set up your environment
and run the Elixir-based Symphony implementation, including its bounded reviewer dispatch and
retry protections. For the PRF host workflow, interactive/JJQ work and Symphony use separate staging
refs (`agent-c-staging` and `symphony-staging`) so their writers cannot race. Reviewer-approved
Symphony candidates receive a fast screen, then compatible candidates receive full staging
qualification together. Interactive `jjq run` uses `bb backstop:fast` for shorter feedback; integration
still requires full validation on the exact assembled candidate before `integration` moves.
An isolated integration-reviewer lane can review that assembled candidate and record exact-range
evidence; `prf-dev` still performs aggregate admission and guarded integration promotion.
You can also ask your favorite coding agent to help with the setup:

> Set up Symphony for my repository based on
> https://github.com/openai/symphony/blob/main/elixir/README.md

The Elixir reference implementation also has an experimental, disabled-by-default LLM coordination
path. It can recommend a bounded coding continuation, hand scoped work to an explicitly configured
recipient lane, request cross-agent reconciliation, acknowledge an already routed independent review
handoff, or block. Delegation, reconciliation targets, and recipient-lane acceptance are opt-in.
Reconciliation uses the same bounded, durable specialist-report route as delegation and counts
against its depth budget. Reviewer polling and all review, staging, integration, and publication
authority remain in their existing host-controlled lanes. A specialist report returns to the
originating coordinator for the next decision; the specialist cannot approve its own output. The
bounded planning context is durably recorded before each planner call for restart recovery and audit.
The coordinator may propose completion only when host eligibility verifies the exact candidate's
independent review and non-legacy staging receipt; completion is recorded locally and does not change
Linear state or protected bookmarks.

---

## License

This project is licensed under the [Apache License 2.0](LICENSE).
