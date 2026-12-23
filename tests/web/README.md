# Tests owned by D

Add offline behavior tests for `kit/team_agent/web/`. Use a fake ToolContext
so this suite does not depend on another member's implementation, API keys,
Docker, or real task data. Add runtime evidence separately in
`docs/modules/D-web.md`. This directory currently has no feature tests
because its specialized tools have not been implemented.
