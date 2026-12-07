"""spec.filesystem → the AgentCore ``filesystemConfigurations`` union list.

One mapping for every method that mounts storage: each of them is published as
an AgentCore Runtime, and the list goes into the runtime version the deploy
builds (``version_build``). Which mounts a spec may ask for is ``AgentSpec``'s
rule, not this module's.

UpdateAgentRuntime *clears* an omitted ``filesystemConfigurations``, so the list
is part of every version that is built.
"""

from app.schemas.agent import AgentSpec


def filesystem_configurations(spec: AgentSpec) -> list[dict]:
    """The AWS shapes for ``spec.filesystem``; ``[]`` when nothing is mounted."""
    fs = spec.filesystem
    out: list[dict] = []
    if fs.session_storage:
        out.append({"sessionStorage": {"mountPath": fs.session_storage.mount_path}})
    for mount in fs.s3_files:
        out.append({"s3FilesAccessPoint": {
            "accessPointArn": mount.access_point_arn, "mountPath": mount.mount_path,
        }})
    for mount in fs.efs:
        out.append({"efsAccessPoint": {
            "accessPointArn": mount.access_point_arn, "mountPath": mount.mount_path,
        }})
    return out
