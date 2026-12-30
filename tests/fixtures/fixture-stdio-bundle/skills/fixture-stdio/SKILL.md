---
name: fixture-stdio
description: Fixture skill paired with the fixture-stdio-bundle stdio MCP server for E2E verification.
---

# Fixture Stdio Bundle Skill

This skill is paired with the `fixture-stdio-bundle` stdio MCP server (`shub-fixture-stdio-bundle--echo`), which exposes the `ping` tool.

When asked to verify `fixture-stdio`, call the MCP `ping` tool and return the resulting `FIXTURE_STDIO_PING_OK` marker verbatim.
