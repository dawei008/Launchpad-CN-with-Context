# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.

"""MCP tool definitions — 2 discovery + 4 execution."""

from mcp.types import ToolAnnotations

# What ``tools/list`` says about every tool of this server (MCP tool annotations). Each tool
# reads: metric definitions, the schema, a governed query (a write request is refused),
# a translation, a document search, a graph walk. What the service records about a call
# (the audit line, the query trace history, the call counters of a service runtime) is not
# a change the tool makes to its environment. The domain is the namespace's own data, not
# an open world. ``destructiveHint`` and ``idempotentHint`` mean something only for a tool
# that is not read-only, so they are left out.
READ_ONLY = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
