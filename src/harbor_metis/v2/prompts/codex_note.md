You are asked to use these subagents, and you may start them with `spawn_agent` whenever they would help. No further permission is needed.

- Set `agent_type` to `explorer` or `digger`, and do not pass your conversation on to it (leave `fork_context` off, or set `fork_turns` to "none"). A subagent sees only your message, so put everything it needs there: the direction, the cause it addresses, the files and the current score.
- They run in the background. Keep working on something else, then collect a report with `wait_agent`. A digger can take an hour or more, so use long timeouts. A wait that times out does not stop the subagent.
- If you have a `close_agent` tool, close each subagent once you have its report. Finished ones that stay open use up the number you may have.
- The run ends when you end your turn, and a subagent that is still running then is lost. Before you finish, wait for every one whose result you want.
