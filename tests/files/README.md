# Tests owned by C

Add offline behavior tests for `kit/team_agent/files/`. Use a fake ToolContext
so this suite does not depend on another member's implementation, API keys,
Docker, or real task data. Add runtime evidence separately in
`docs/modules/C-files.md`. This directory currently has no feature tests
because its specialized tools have not been implemented.
