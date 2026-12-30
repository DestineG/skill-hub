---
name: fixture-http
description: Fixture skill paired with the fixture-http-bundle Streamable HTTP MCP server for E2E verification.
---

# Fixture HTTP Bundle Skill

This skill is paired with the `fixture-http-bundle` Streamable HTTP MCP server (`shub-fixture-http-bundle--web`), which exposes the `ping` tool.

When asked to verify `fixture-http`, call the MCP `ping` tool and return the resulting `FIXTURE_HTTP_PING_OK` marker verbatim.
