"""COA unified entry: one HTTPS origin in front of the API, the identity provider and AgentCore."""

FORWARDED_TOKEN_HEADER = "X-Amzn-Bedrock-AgentCore-Runtime-Custom-Coa-User-Token"
"""Request header that carries the caller's verified ID token to an AgentCore runtime (IAM inbound)."""

__all__ = ["FORWARDED_TOKEN_HEADER"]
