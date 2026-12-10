# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.

"""Flow tests for scripts/destroy.sh against fake `aws` and `pnpm`, one scenario per
teardown seen on COA dev deployments."""

from __future__ import annotations

import json
import os
import re
import subprocess
import textwrap
from pathlib import Path

import pytest
from deploy_fixtures import PREFIX

pytestmark = pytest.mark.unit

_REPO = Path(__file__).resolve().parents[2]
_SCRIPT = _REPO / "scripts" / "destroy.sh"


def _failed(logical: str, physical: str, rtype: str, reason: str) -> str:
    return (
        f'{{"LogicalResourceId":"{logical}","PhysicalResourceId":"{physical}",'
        f'"ResourceType":"{rtype}","ResourceStatus":"DELETE_FAILED","ResourceStatusReason":"{reason}"}}'
    )


_SG = _failed("McpSGB45EC69C", "sg-mcp", "AWS::EC2::SecurityGroup", "resource sg-mcp has a dependent object")
_RUNTIME = _failed("McpRuntimeC9F015E5", "coa3_dev_mcp_server-BBB", "AWS::BedrockAgentCore::Runtime", "Access denied")
_MCP_FAILURES = {
    "pinned": _SG,
    "wait": _SG,
    "runtime": _RUNTIME,
    "rerun": _RUNTIME,
    "rerundeleting": _RUNTIME,
    "bucket": _failed(
        "SourcesAccessLogsBucket1E4BB12D", "coa3-dev-sources-logs", "AWS::S3::Bucket", "The bucket is not empty"
    ),
    "unknown": _failed("SomeRole", "role", "AWS::IAM::Role", "Internal failure"),
    "rtfailed": _RUNTIME,
    # Another stack's group that the runtimes use too (the identity stack's JwksClientSG in a real
    # deployment), held by AgentCore's ENIs when its stack is deleted.
    "jwks": _failed(
        "JwksClientSGF05C680C", "sg-jwks", "AWS::EC2::SecurityGroup", "resource sg-jwks has a dependent object"
    ),
}
_SUBNET = _failed("Subnet1", "subnet-1", "AWS::EC2::Subnet", "The subnet has dependencies and cannot be deleted.")
_NAMESPACE = _failed("Ns", "ns-1", "AWS::ServiceDiscovery::PrivateDnsNamespace", "Namespace has services")
_NETWORK_SG = _failed(
    "LambdaSG9DBFCFB7", "sg-lambda", "AWS::EC2::SecurityGroup", "resource sg-lambda has a dependent object"
)
_CONNECTOR_SG = _failed(
    "ConnectorSG4C9B3C14", "sg-connector", "AWS::EC2::SecurityGroup", "resource sg-connector has a dependent object"
)
_NETWORK_FAILURES = {
    "netfail": _NAMESPACE,
    "heldnetfail": _NAMESPACE,
    "netsgpinned": _NETWORK_SG,
    "glue_held": _CONNECTOR_SG,
    "glue_rolealias_sg": _CONNECTOR_SG,
}

# Fake AWS CLI. State lives in files under $FAKE_STATE so a scenario can move
# through "failed once, then fixed" the way the real stacks do.
_FAKE_AWS = textwrap.dedent(
    r"""
    #!/usr/bin/env bash
    S=$FAKE_SCENARIO; ST=$FAKE_STATE
    echo "aws $*" >> "$ST/calls.log"
    a="$*"
    gone() { echo "An error occurred (ValidationError): Stack with id $1 does not exist" >&2; exit 254; }
    # AgentCore still holds the runtime security groups' ENIs.
    billable="contains(['AWS::EC2::NatGateway','AWS::EC2::EIP','AWS::EC2::VPCEndpoint'], ResourceType)"
    held() {
      case "$S" in
        pinned|wait|runtime|retry|imported|natleft|heldnetfail|netsgpinned|listfail|throttle) return 0 ;;
        lambdapinned|foreigneni|glue_agentcore) return 0 ;;
        jwks*) [ ! -f "$ST/enis-released" ]; return ;;
        gd_held|gd_heldnoflag|gd_sgonly|gd_recreated|gd_vpclookupfail|gd_epdeny) return 0 ;;
        released)  # AWS lets go during the ENI wait
          [ -f "$ST/network-deleting" ] || return 0
          n=$(cat "$ST/eni-lookups" 2>/dev/null || echo 0); echo $((n + 1)) > "$ST/eni-lookups"
          [ "$n" -lt 4 ]; return ;;
      esac
      return 1
    }
    # Federated Glue connections, "<name>:<status>:<prefix-env of its role>:<security group>".
    GLUE_OURS=coa3devds_0123456789abcdef
    denied() { echo "An error occurred (AccessDeniedException) when calling the $1 operation" >&2; exit 254; }
    glue_connections() {
      ours=$GLUE_OURS
      case "$S" in
        glue_inprogress) echo "$ours:IN_PROGRESS:coa3-dev:sg-connector" ;;
        glue_fn_many)  # more than one call to the creator carries
          for i in 0 1 2 3 4 5 6 7 8 9 a b; do echo "coa3devds_000000000000000$i:READY:coa3-dev:sg-connector"; done ;;
        glue_several|glue_fn_several)  # three of ours; aliases (same name shape, other role), a sibling, another group
          echo "$ours:READY:coa3-dev:sg-connector coa3devds_fedcba9876543210:FAILED:coa3-dev:sg-connector
            coa3devds_00112233445566aa:READY:coa3-dev:sg-connector coa3devds_aaaaaaaaaaaaaaaa:READY:COA3-dev:sg-alias
            coa3devds_bbbbbbbbbbbbbbbb:READY:coa3-d-ev:sg-alias2 coa3dev1ds_cccccccccccccccc:READY:coa3-dev-1:sg-sibling
            coa3devds_dddddddddddddddd:READY:coa3-dev:sg-other demo-pg:READY:demo:sg-connector" ;;
        glue_rolealias_sg) echo "coa3devds_aaaaaaaaaaaaaaaa:READY:COA3-dev:sg-connector" ;;  # an alias's, on our group
        glue_foreign_available_eni) echo "demo-pg:READY:demo:sg-connector" ;;
        glue_dangling|glue_orphancatalog|glue_nosg) ;;  # deleted by an earlier run, which left the rest
        glue_*) echo "$ours:READY:coa3-dev:sg-connector" ;;
      esac
    }
    rt=coa3_dev; [ "$S" = otherenv ] && rt=coa3_dev_b  # otherenv: a sibling env took over the pointers
    # Task definitions with an ACTIVE revision (vkg_taskdefs*): the template family (CloudFormation's),
    # two namespaces' families, a sibling deployment's and one that only begins alike.
    active_task_definitions() {
      [[ "$S" == vkg_taskdefs* ]] || return 0
      for one in coa3-dev-vkg-service:7 coa3-dev-vkg-ns1:1 coa3-dev-vkg-ns1:2 coa3-dev-vkg-ns10:1 \
          coa3-dev-b-vkg-ns1:1 coa3-dev-vkgx:1; do
        one="arn:aws:ecs:us-east-1:123456789012:task-definition/$one"
        grep -qxF "$one" "$ST/td-deregistered" 2>/dev/null || echo "$one"
      done
    }
    # Athena workgroups ($FAKE_WORKGROUPS): "<name>|<managed tag>|<namespace tag>|<full or empty>".
    workgroups() {
      for w in ${FAKE_WORKGROUPS:-}; do
        grep -qxF "${w%%|*}" "$ST/wg-deleted" 2>/dev/null || echo "$w"
      done
    }
    # EventBridge rules ($FAKE_RULES), each with one target until it is removed.
    rules() {
      for r in ${FAKE_RULES:-}; do
        grep -qxF "$r" "$ST/rules-deleted" 2>/dev/null || echo "$r"
      done
    }
    arg() { sed -E "s/.* $1 ([^ ]+).*/\1/" <<< " $a"; }
    # GuardDuty Runtime Monitoring's endpoint and security group (gd_* scenarios), as
    # describe-vpc-endpoints / describe-security-groups rows: id, service or name, VPC, owner, tag.
    gds=com.amazonaws.us-east-1.guardduty-data
    gd_endpoints() {
      case "$S" in
        gd_othervpc) printf 'vpce-gd\t%s\tvpc-other\t123456789012\ttrue\n' "$gds"; return ;;
        gd_forged) printf 'vpce-s3\tcom.amazonaws.us-east-1.s3\tvpc-123\t123456789012\ttrue\n'; return ;;
        gd_untagged) printf 'vpce-gd\t%s\tvpc-123\t123456789012\tNone\n' "$gds"; return ;;
        gd_otherowner) printf 'vpce-gd\t%s\tvpc-123\t999999999999\ttrue\n' "$gds"; return ;;
        gd_sgonly|gd_sgname|gd_step7|gd_imported|gd_vpclookupfail|gd_epdeny) return ;;
        gd_*) ;;
        *) return ;;
      esac
      if [ ! -f "$ST/gd-ep-deleted" ] || [ "$S" = gd_slow ]; then  # gd_slow: still deleting
        printf 'vpce-gd\t%s\tvpc-123\t123456789012\ttrue\n' "$gds"
      elif [ "$S" = gd_recreated ] && [ -f "$ST/network-deleting" ] && [ ! -f "$ST/gd-ep2-deleted" ]; then
        printf 'vpce-gd2\t%s\tvpc-123\t123456789012\ttrue\n' "$gds"  # put back while the network stack deletes
      fi
    }
    gd_sgs() {
      case "$S" in
        gd_sgname) printf 'sg-gdx\tGuardDutyManagedSecurityGroup-vpc-other\tvpc-123\t123456789012\ttrue\n'
          printf 'sg-gdy\tlaunch-wizard-1\tvpc-123\t123456789012\ttrue\n'; return ;;
        gd_othervpc|gd_forged|gd_step7|gd_imported) return ;;
        gd_*) [ -f "$ST/gd-sg-deleted" ] \
          || printf 'sg-gd\tGuardDutyManagedSecurityGroup-vpc-123\tvpc-123\t123456789012\ttrue\n' ;;
      esac
    }
    gd_blocks() {
      gd_endpoints | grep -q "$gds"$'\t'vpc-123 || gd_sgs | grep -q 'GuardDutyManagedSecurityGroup-vpc-123'
    }
    case "$a" in
      *"describe-vpc-endpoints"*"--vpc-endpoint-ids"*)  # the wait for a deleted one
        [ "$S" = gd_slow ] && echo vpce-gd ;;
      *"describe-vpc-endpoints"*)
        case "$S" in
          gd_epdeny) echo "An error occurred (UnauthorizedOperation) when calling the DescribeVpcEndpoints" \
            "operation: User: arn:aws:sts::123456789012:assumed-role/dev/x is not authorized to perform:" \
            "ec2:DescribeVpcEndpoints" >&2; exit 254 ;;
          gd_lookupfail) echo "An error occurred (RequestLimitExceeded) when calling the DescribeVpcEndpoints" \
            "operation" >&2; exit 254 ;;
        esac
        gd_endpoints ;;
      *"delete-vpc-endpoints"*)
        if [ "$S" = gd_denied ]; then
          echo "An error occurred (UnauthorizedOperation): explicit deny in a service control policy" >&2; exit 254
        fi
        if [ "$S" = gd_unsuccessful ]; then  # refused, with exit status 0
          printf 'vpce-gd\tOperationNotPermitted\tThe endpoint cannot be deleted now\n'; exit 0
        fi
        if [[ "$a" == *vpce-gd2* ]]; then touch "$ST/gd-ep2-deleted"; else touch "$ST/gd-ep-deleted"; fi ;;
      *"describe-security-groups"*"GuardDutyManagedSecurityGroup-"*) gd_sgs ;;
      *"delete-security-group"*"sg-gd"*)
        if [ "$S" = gd_sgretry ] && [ ! -f "$ST/gd-sg-tried" ]; then
          touch "$ST/gd-sg-tried"; echo "An error occurred (DependencyViolation)" >&2; exit 254
        fi
        touch "$ST/gd-sg-deleted" ;;
      *"describe-vpcs"*)
        [ "$S" = gd_vpcgone ] && { echo "An error occurred (InvalidVpcID.NotFound)" >&2; exit 254; }
        [ "$S" = gd_vpcowner ] && echo 999999999999 || echo 123456789012 ;;
      *"describe-subnets"*)
        [ "$S" = gd_subnetfail ] && { echo "An error occurred (RequestLimitExceeded)" >&2; exit 254; }
        printf 'subnet-1\tsubnet-2\n' ;;
      *"ram list-resources"*)
        sn=arn:aws:ec2:us-east-1:123456789012:subnet
        case "$S" in
          gd_shared) echo "$sn/subnet-2" ;;
          gd_rampaged) printf '%s\t%s\n%s\n' "$sn/subnet-8" "$sn/subnet-2" "$sn/subnet-9" ;;  # a line per page
          gd_ramfail) echo "An error occurred (ThrottlingException)" >&2; exit 254 ;;
          gd_ramdeny) echo "An error occurred (AccessDeniedException) when calling the ListResources operation:" \
            "User: arn:aws:sts::123456789012:assumed-role/dev/x is not authorized to perform: ram:ListResources" >&2
            exit 254 ;;
        esac ;;
      # The stack that owns the VPC a deployment was handed (SCL_DESTROY_VPC_STACK, gd_vpcstack* scenarios).
      *"list-stack-resources"*"lpcoa-dev-vpc"*"AWS::EC2::VPC'"*)
        case "$S" in
          gd_vpcstack_othervpc) echo vpc-999 ;;
          gd_vpcstack_novpc) echo None ;;
          gd_vpcstack_twovpcs) printf 'vpc-123\tvpc-999\n' ;;
          gd_vpcstack_nostack) gone lpcoa-dev-vpc ;;
          gd_vpcstack_denied) denied ListStackResources ;;
          gd_vpcstack*) echo vpc-123 ;;
          *) echo "UNHANDLED aws $a" >> "$ST/unhandled.log" ;;
        esac ;;
      *"list-stack-resources"*"lpcoa-dev-vpc"*"StackResourceSummaries[].PhysicalResourceId"*)
        printf 'vpc-123\tsubnet-1\tnat-1\tvpce-ours\n' ;;
      *"list-stack-resources"*"coa3-dev-network"*"StackResourceSummaries[].PhysicalResourceId"*)
        case "$S" in
          gd_stackfail) echo "An error occurred (Throttling): Rate exceeded" >&2; exit 254 ;;
          gd_stackpaged) printf 'vpc-123\tsubnet-1\tvpce-ours\nnat-1\n' ;;  # a line per page
          *) printf 'vpc-123\tsubnet-1\tnat-1\tvpce-ours\n' ;;
        esac ;;
      *"configure get region"*) echo us-east-1 ;;
      *"sts get-caller-identity"*"--query Arn"*) echo arn:aws:sts::123456789012:assumed-role/Admin/me ;;
      *"sts get-caller-identity"*) echo 123456789012 ;;
      *"iam get-role --role-name Admin"*) echo arn:aws:iam::123456789012:role/Admin ;;
      *"ssm get-parameter"*"/serve/runtime-arn"*)
        [[ "$S" == rerun* ]] && exit 255
        [[ "$S" == jwks* ]] && { [ -f "$ST/runtimes-gone" ] || [ "$S" != jwks ]; } && exit 255
        echo "arn:aws:bedrock-agentcore:us-east-1:1:runtime/${rt}_context_manager-AAA" ;;
      *"ssm get-parameter"*"/mcp/runtime-arn"*)
        [[ "$S" == rerun* ]] && exit 255
        [[ "$S" == jwks* ]] && { [ -f "$ST/runtimes-gone" ] || [ "$S" != jwks ]; } && exit 255
        echo "arn:aws:bedrock-agentcore:us-east-1:1:runtime/${rt}_mcp_server-BBB" ;;
      # What the identity provider leaves behind, looked for once the stacks are gone: nothing here.
      *"ssm get-parameter"*"--name /coa3/config"*) echo "An error occurred (ParameterNotFound)" >&2; exit 254 ;;
      *"secretsmanager list-secrets"*"Key=name,Values=coa3-dev-idp/users/"*) ;;
      *"secretsmanager list-secrets"*"Key=name,Values=coa3-dev-idp/login/"*) ;;
      # What no stack owns, looked for once the stacks are gone (report_unowned_leftovers).
      *"ssm get-parameters-by-path"*"--path /coa3/dev "*)
        [ -z "${FAKE_LEFTOVERS:-}" ] && exit 0
        printf '%s\t%s\n' /coa3/dev/deploy/inputs/SCL_PREFIX /coa3/dev/deploy/record/release ;;
      *"logs describe-log-groups"*"/aws/lambda/coa3-dev-"*)
        [ -z "${FAKE_LEFTOVERS:-}" ] && exit 0
        printf '%s\t%s\n' /aws/lambda/coa3-dev-vkg-reload /aws/lambda/coa3-dev-b-vkg-reload ;;
      *"logs describe-log-groups"*"/aws/bedrock-agentcore/runtimes/coa3_dev_"*)
        [ -z "${FAKE_LEFTOVERS:-}" ] && exit 0
        echo /aws/bedrock-agentcore/runtimes/coa3_dev_mcp_svc_launchpad-AbCdEf1234-DEFAULT ;;
      *"logs delete-log-group"*|*"ssm delete-parameter "*) : ;;
      *"ssm get-parameter"*"/coa3/dev/network/vpc-id"*)
        case "$S" in
          gd_vpcstack*) [ -f "$ST/network-gone" ] && exit 255; echo vpc-123 ;;
          *) exit 255 ;;
        esac ;;
      *"ssm get-parameter"*) exit 255 ;;

      *"get-agent-runtime"*"--query status"*)
        case "$S" in
          runtime) echo "An error occurred (ThrottlingException)" >&2; exit 254 ;;  # unreadable
          rerundeleting) echo DELETING ;;
          rtfailed) echo DELETE_FAILED ;;
          onefail) [[ "$a" == *context_manager-AAA* ]] && { echo READY; exit 0; }
            echo "An error occurred (ResourceNotFoundException)" >&2; exit 254 ;;
          *) echo "An error occurred (ResourceNotFoundException)" >&2; exit 254 ;;
        esac ;;
      *"get-agent-runtime"*"context_manager-AAA"*)
        if [[ "$S" == jwks* ]]; then printf 'sg-serve\tsg-jwks\n'; else echo sg-serve; fi ;;
      *"get-agent-runtime"*"mcp_server-BBB"*)
        if [[ "$S" == jwks* ]]; then printf 'sg-mcp\tsg-jwks\n'; else echo sg-mcp; fi ;;
      *"delete-agent-runtime"*)
        if [ "$S" = onefail ] && [[ "$a" == *context_manager-AAA* ]]; then
          echo "An error occurred (Conflict)" >&2; exit 254
        fi
        echo '{}' ;;
      *"describe-security-groups"*"group-name"*)
        [ "$S" = rerunsgfail ] && { echo "An error occurred (RequestLimitExceeded)" >&2; exit 254; }
        if [ "$S" = sgfailonce ] && [ ! -f "$ST/sg-lookup-failed" ]; then
          touch "$ST/sg-lookup-failed"; echo "An error occurred (RequestLimitExceeded)" >&2; exit 254
        fi
        [ -f "$ST/sgs-deleted" ] || printf 'sg-serve\tsg-mcp\n' ;;
      # A group kept out of its stack's delete (jwks*), or one an older run left so (jwksorphan*): in
      # no stack, found by the tag CloudFormation gave it. FAKE_TAGGED_SGS: other groups in the account,
      # "<group>:<vpc>:<stack>". Answered as EC2 does: only those of the stacks and the VPC filtered on.
      *"describe-security-groups"*"--group-ids sg-jwks"*)
        [ -f "$ST/jwks-deleted" ] && { echo "An error occurred (InvalidGroup.NotFound)" >&2; exit 254; }
        if [[ "$a" == *stack-name* ]]; then echo coa3-dev-mcp; else echo '{}'; fi ;;
      *"describe-security-groups"*"tag:aws:cloudformation:stack-name"*)
        echo "$a" >> "$ST/tag-searches"
        stacks=",$(sed -E 's/.*Name=tag:aws:cloudformation:stack-name,Values=([^ ]+).*/\1/' <<< "$a"),"
        vpc=""; [[ "$a" == *"Name=vpc-id,Values="* ]] && vpc=$(sed -E 's/.*Name=vpc-id,Values=([^ ]+).*/\1/' <<< "$a")
        all=${FAKE_TAGGED_SGS:-}
        [[ "$S" == jwksorphan* ]] && [ ! -f "$ST/jwks-deleted" ] && all="sg-jwks:vpc-123:coa3-dev-mcp $all"
        for one in $all; do
          IFS=: read -r g v k <<< "$one"
          [[ "$stacks" == *",$k,"* ]] && { [ -z "$vpc" ] || [ "$vpc" = "$v" ]; } && printf '%s\t%s\t%s\n' "$g" "$v" "$k"
        done ;;
      *"describe-security-groups"*"--group-ids sg-"*"stack-name"*)  # the group's owner stack
        if [ "$S" = sgnotfound ] && [[ "$a" == *sg-mcp* ]]; then
          echo "An error occurred (InvalidGroup.NotFound)" >&2; exit 254
        fi
        if [[ "$a" == *sg-mcp* ]]; then echo coa3-dev-mcp; else echo coa3-dev-serve; fi ;;
      *"describe-security-groups"*) echo None ;;
      *"create-tags"*) : ;;
      *"delete-security-group"*"sg-mcp"*)
        if [ "$S" = sgnotfound ]; then echo "An error occurred (InvalidGroup.NotFound)" >&2; exit 254; fi
        if [ "$S" = sgretry ] && [ ! -f "$ST/sg-tried" ]; then
          touch "$ST/sg-tried"; echo "An error occurred (DependencyViolation)" >&2; exit 254
        fi
        touch "$ST/sgs-deleted" ;;
      *"delete-security-group"*"sg-jwks"*) touch "$ST/jwks-deleted" ;;
      *"delete-security-group"*"sg-theirs"*|*"delete-security-group"*"sg-network-own"*)
        echo "$a" >> "$ST/wrong-deletes" ;;
      *"delete-security-group"*) touch "$ST/sgs-deleted" ;;
      *"describe-network-interfaces"*"Values=sg-connector"*)  # ENIs of federated Glue connections
        case "$S" in
          glue_held|glue_rolealias_sg) printf 'eni-glue1\tin-use\tvpc-123\t5baf48d80110-POSTGRESQL\n' ;;
          glue_foreign_available_eni) printf 'eni-glue-foreign\tavailable\tvpc-123\t5baf48d80110-POSTGRESQL\n' ;;
          glue_enilookupfail) echo "An error occurred (UnauthorizedOperation)" >&2; exit 254 ;;
          glue_orphan)  # one Glue detached but left; one it releases after a few lookups; not Glue's
            [ -f "$ST/glue-orphan-deleted" ] || printf 'eni-glue-orphan\tavailable\tvpc-123\t5baf48d80110-POSTGRESQL\n'
            n=$(cat "$ST/glue-eni-lookups" 2>/dev/null || echo 0); echo $((n + 1)) > "$ST/glue-eni-lookups"
            [ "$n" -lt 3 ] && printf 'eni-glue-attached\tin-use\tvpc-123\t0123456789ab-MYSQL\n'
            printf 'eni-lambda2\tavailable\tvpc-123\tAWS Lambda VPC ENI-coa3-dev-x\n' ;;
        esac ;;
      *"delete-network-interface"*"eni-glue-orphan"*) touch "$ST/glue-orphan-deleted" ;;
      *"delete-network-interface"*"eni-glue-foreign"*) : ;;
      *"glue get-connections"*)
        [[ "$S" == glue_listdeny || "$S" == glue_fn_listdeny ]] && denied GetConnections
        if [ "$S" = glue_listonce ] && [ ! -f "$ST/glue-listed" ]; then  # throttled in step 5 only
          touch "$ST/glue-listed"
          echo "An error occurred (ThrottlingException) when calling the GetConnections operation" >&2; exit 254
        fi
        for c in $(glue_connections); do
          IFS=: read -r name status owner sg <<< "$c"
          [ -f "$ST/glue-deleted-$name" ] && continue
          role="arn:aws:iam::123456789012:role/$owner-federated-catalog-role"
          printf '%s\t%s\t%s\t%s\n' "$name" "$status" "$role" "$sg"
        done ;;
      *"glue get-connection "*"Connection.Status"*)  # glue_inprogress: READY on the third look
        n=$(cat "$ST/glue-polls" 2>/dev/null || echo 0); echo $((n + 1)) > "$ST/glue-polls"
        if [ "$n" -lt 2 ]; then echo IN_PROGRESS; else echo READY; fi ;;
      *"glue get-connection "*) echo "An error occurred (EntityNotFoundException)" >&2; exit 254 ;;
      *"glue delete-catalog"*)  # glue_lfadmin: a data lake administrator, once it granted itself DROP
        if [ -f "$ST/glue-catalog-dropped" ]; then  # an administrator ran the printed commands
          echo "An error occurred (EntityNotFoundException) when calling the DeleteCatalog operation" >&2; exit 254
        fi
        if [ "$S" = glue_catalogdeny ] || { [[ "$S" == glue_lfadmin* ]] && [ ! -f "$ST/glue-drop-granted" ]; }; then
          echo "An error occurred (AccessDeniedException) when calling the DeleteCatalog operation:" \
            "Insufficient Lake Formation permission(s): Required Drop on Catalog" >&2; exit 254
        fi
        case "$S" in
          glue_lfadmin_dropfails|glue_lfadmin_revokefail)  # granted, but the delete itself fails
            echo "An error occurred (InternalServiceException) when calling the DeleteCatalog operation" >&2
            exit 254 ;;
          glue_lfadmin_retrynotfound)  # someone else dropped it in between
            echo "An error occurred (EntityNotFoundException) when calling the DeleteCatalog operation" >&2
            exit 254 ;;
        esac ;;
      *"lakeformation grant-permissions"*)
        [[ "$S" == glue_lfadmin* ]] || denied GrantPermissions
        touch "$ST/glue-drop-granted" ;;
      *"lakeformation revoke-permissions"*)
        [ "$S" = glue_lfadmin_revokefail ] && denied RevokePermissions
        rm -f "$ST/glue-drop-granted" ;;
      *"lakeformation deregister-resource"*)
        [ "$S" = glue_deregdeny ] && denied DeregisterResource
        touch "$ST/glue-deregistered" ;;
      *"glue delete-connection"*)
        [ "$S" = glue_deletedeny ] && denied DeleteConnection
        name=${a##*--connection-name }; touch "$ST/glue-deleted-${name%% *}" ;;
      *"lakeformation list-resources"*)  # a registration whose connection an earlier run deleted
        case "$S" in glue_dangling|glue_deregdeny)
          [ -f "$ST/glue-deregistered" ] || echo "arn:aws:glue:us-east-1:123456789012:connection/$GLUE_OURS" ;;
        esac ;;
      *"glue get-catalogs"*)
        case "$S" in
          glue_catalogdeny|glue_orphancatalog) echo "$GLUE_OURS" ;;
          glue_several) printf 'coa3devds_aaaaaaaaaaaaaaaa\tcoa3dev1ds_cccccccccccccccc\n' ;;  # theirs
        esac ;;
      *"describe-network-interfaces"*"group-id"*)
        case "$S" in
          enideny) echo "An error occurred (UnauthorizedOperation)" >&2; exit 254 ;;
          foreign) echo interface ;;
          *) if held; then printf 'agentic_ai\tagentic_ai\n'; fi ;;
        esac ;;
      *"describe-network-interfaces"*"InterfaceType=='agentic_ai'"*)  # AgentCore's, with their groups
        held && printf 'eni-ac\tsg-serve sg-mcp\n'
        [ "$S" = gd_otherac ] && printf 'eni-ac-other\tsg-other\n' ;;
      *"describe-network-interfaces"*"vpc-id"*"agentic_ai"*)  # ENIs that are not AgentCore's
        [ "$S" = foreigneni ] && printf 'eni-foreign\tinterface\tRDSNetworkInterface\n'
        if [[ "$S" == gd_* ]]; then  # the network stack's own until its delete, then GuardDuty's
          [ -f "$ST/network-deleting" ] || printf '%s\n' $'eni-nat\tnat_gateway\tInterface for NAT Gateway nat-1' \
            $'eni-ep\tvpc_endpoint\tVPC Endpoint Interface vpce-ours'
          gd_endpoints | while IFS=$'\t' read -r id svc vpc _; do
            [ "$svc" = "$gds" ] && [ "$vpc" = vpc-123 ] \
              && printf 'eni-%s\tvpc_endpoint\tVPC Endpoint Interface %s\n' "$id" "$id"
          done
          [ "$S" = gd_foreign ] && printf 'eni-foreign\tinterface\tRDSNetworkInterface\n'
          # Another component's host in the shared VPC, until its own stack is deleted.
          [ "$S" = gd_vpcstack_host ] && [ ! -f "$ST/host-gone" ] && printf 'eni-host\tinterface\tNone\n'
          [ "$S" = gd_transient ] && [ ! -f "$ST/network-deleting" ] \
            && printf 'eni-detaching\tinterface\tRDSNetworkInterface\n'  # gone once the stack's delete fails
        fi ;;
      *"describe-network-interfaces"*"available"*)
        case "$S" in
          lambda) [ -f "$ST/lambda-eni-deleted" ] || printf 'eni-lambda1\tAWS Lambda VPC ENI-coa3-dev-old-fn\n' ;;
          lambdapinned)  # detached while CloudFormation deleted the network stack
            [ -f "$ST/network-deleting" ] && [ ! -f "$ST/lambda-eni-deleted" ] \
              && printf 'eni-lambda1\tAWS Lambda VPC ENI-coa3-dev-old-fn\n' ;;
        esac ;;
      # The federation provisioner, whose role created the federated catalogs. Not there in the
      # glue_* scenarios (what the operator can delete without it) other than glue_fn_*, nor once
      # step 6 has deleted its stack.
      *"lambda get-function"*"coa3-dev-sources-federation-provisioner"*)
        [ "$S" = glue_fn_unknown ] && denied GetFunction
        if { [[ "$S" == glue_* ]] && [[ "$S" != glue_fn_* ]]; } || grep -q "cdk destroy" "$ST/calls.log"; then
          echo "An error occurred (ResourceNotFoundException)" >&2; exit 254
        fi
        echo coa3-dev-sources-federation-provisioner ;;
      *"lambda invoke"*"coa3-dev-sources-federation-provisioner"*)
        [ "$S" = glue_fn_invokefail ] && denied Invoke
        request=$(echo "$a" | sed -E 's/.*--payload fileb:\/\/([^ ]+).*/\1/'); reply=${a##* }
        cat "$request" >> "$ST/creator-requests"; echo >> "$ST/creator-requests"
        if [ "$S" = glue_fn_old ]; then  # a function from before this call existed
          printf '{"errorMessage": "\047datasourceId\047", "errorType": "KeyError"}' > "$reply"
          echo '{"StatusCode": 200, "FunctionError": "Unhandled"}'; exit 0
        fi
        if [ "$S" = glue_fn_crash ]; then
          echo '{"errorMessage": "names must be a list", "errorType": "ValueError"}' > "$reply"
          echo '{"StatusCode": 200, "FunctionError": "Unhandled"}'; exit 0
        fi
        entries=""
        for name in $(grep -o 'coa3devds_[0-9a-f]*' "$request"); do
          if [ "$S" = glue_fn_left ] && [ ! -f "$ST/creator-fixed" ]; then
            entries+="{\"name\":\"$name\",\"outcome\":\"left\",\"left\":[\"catalog\",\"registration\",\"connection\"],"
            entries+="\"reason\":\"DeleteCatalog: InternalServiceException: try later\"},"
          elif [ "$S" = glue_fn_refused ]; then
            entries+="{\"name\":\"$name\",\"outcome\":\"refused\",\"left\":[],"
            entries+="\"reason\":\"its connection is not in this deployment's connector security group\"},"
          elif [ "$S" = glue_fn_silent ]; then :  # an answer that leaves the name out
          else
            touch "$ST/glue-deleted-$name"
            entries+="{\"name\":\"$name\",\"outcome\":\"gone\",\"left\":[],\"reason\":\"\"},"
          fi
        done
        native=""
        if grep -q '"nativeGrants": true' "$request"; then
          native=',"nativeGrants":{"principal":"arn:aws:iam::123456789012:role/coa3-dev-serve",'
          case "$S" in
            glue_fn_native_left)
              native+='"revoked":[],"left":["sales"],"reason":"RevokePermissions: AccessDeniedException: no"}' ;;
            glue_fn_native) native+='"revoked":["sales","ops"],"left":[],"reason":""}' ;;
            *) native+='"revoked":[],"left":[],"reason":""}' ;;
          esac
        fi
        printf '{"teardown":{"version":1,"federated":[%s]%s}}' "${entries%,}" "$native" > "$reply"
        echo '{"StatusCode": 200}' ;;
      *"lambda get-function"*) echo "An error occurred (ResourceNotFoundException)" >&2; exit 254 ;;
      *"delete-network-interface"*"eni-lambda1"*) touch "$ST/lambda-eni-deleted" ;;
      *"ecs list-services"*)  # vkg_many: more VKG services than DescribeServices takes at once
        case "$S" in
          vkg_many|vkg_batchfail|vkg_batchnone) n=11 ;;
          vkg_drain) n=23 ;;
          vkg_warning|vkg_throttled|vkg_none|vkg_clustergone|vkg_alwaysthrottled|vkg_clustermention) n=3 ;;
          *) n=0 ;;
        esac
        for (( i = 1; i <= n; i++ )); do
          printf 'arn:aws:ecs:us-east-1:123456789012:service/coa3-dev-vkg-cluster/coa3-dev-vkg-ns%s\t' "$i"
        done ;;
      *"ecs update-service"*|*"ecs delete-service"*) echo '{}' ;;
      *"ecs deregister-task-definition"*) arg --task-definition >> "$ST/td-deregistered"; echo '{}' ;;
      # As the API answers: ListTaskDefinitionFamilies matches the beginning of a family name,
      # ListTaskDefinitions a whole family name (its familyPrefix is not a prefix).
      *"ecs list-task-definition-families"*)
        [ "$S" = vkg_taskdefsdenied ] && { echo "An error occurred (AccessDeniedException)" >&2; exit 254; }
        want=$(arg --family-prefix)
        for td in $(active_task_definitions); do
          family=${td##*/}; family=${family%:*}
          [[ "$family" == "$want"* ]] && echo "$family"
        done | sort -u | tr '\n' '\t' ;;
      *"ecs list-task-definitions"*)
        want=$(arg --family-prefix)
        [ "$S" = vkg_taskdefsonedenied ] && [ "$want" = coa3-dev-vkg-ns10 ] \
          && { echo "An error occurred (AccessDeniedException)" >&2; exit 254; }
        for td in $(active_task_definitions); do
          family=${td##*/}; family=${family%:*}
          [ "$family" = "$want" ] && printf '%s\t' "$td"
        done ;;
      # One call is one page of two; the token is followed by the caller.
      *"athena list-work-groups"*)
        [ "${FAKE_ATHENA_DENIED:-}" = list ] && denied ListWorkGroups
        mapfile -t all < <(workgroups); start=0
        [[ "$a" == *"--next-token"* ]] && start=$(arg --next-token | sed 's/^page-//')
        if [ $((start + 2)) -lt "${#all[@]}" ]; then echo "page-$((start + 2))"; else echo None; fi
        names=(); for w in "${all[@]:start:2}"; do names+=("${w%%|*}"); done
        [ ${#names[@]} -gt 0 ] && (IFS=$'\t'; echo "${names[*]}") ;;
      *"athena list-tags-for-resource"*)
        name=$(arg --resource-arn); name=${name##*workgroup/}
        [ "${FAKE_ATHENA_DENIED:-}" = "tags:$name" ] && denied ListTagsForResource
        for w in $(workgroups); do
          IFS='|' read -r n managed namespace _ <<< "$w"
          [ "$n" = "$name" ] || continue
          [ -n "$managed" ] && printf 'coa3:managed\t%s\n' "$managed"
          [ -n "$namespace" ] && printf 'coa3:namespace\t%s\n' "$namespace"
        done ;;
      *"athena delete-work-group"*)  # refused while the workgroup holds query history
        name=$(arg --work-group); found=""
        [ "${FAKE_ATHENA_DENIED:-}" = delete ] && denied DeleteWorkGroup
        for w in $(workgroups); do [ "${w%%|*}" = "$name" ] && found=$w; done
        op="An error occurred (InvalidRequestException) when calling the DeleteWorkGroup operation"
        [ -n "$found" ] || { echo "$op: WorkGroup $name is not found." >&2; exit 254; }
        if [ "${found##*|}" = full ] && [[ "$a" != *"--recursive-delete-option"* ]]; then
          echo "$op: WorkGroup $name is not empty" >&2; exit 254
        fi
        echo "$name" >> "$ST/wg-deleted" ;;
      *"events list-rules"*)
        [ "${FAKE_EVENTS_DENIED:-}" = list ] && denied ListRules
        want=$(arg --name-prefix)
        for r in $(rules); do [[ "$r" == "$want"* ]] && echo "$r"; done | tr '\n' '\t' ;;
      *"events list-targets-by-rule"*)
        grep -qxF "$(arg --rule)" "$ST/rule-targets-removed" 2>/dev/null || echo glue-event-queue ;;
      *"events remove-targets"*)
        [[ "$a" == *"--ids glue-event-queue"* ]] && arg --rule >> "$ST/rule-targets-removed" ;;
      *"events delete-rule"*)  # refused while the rule has a target
        name=$(arg --name)
        [ "${FAKE_EVENTS_DENIED:-}" = delete ] && denied DeleteRule
        if ! grep -qxF "$name" "$ST/rule-targets-removed" 2>/dev/null; then
          echo "An error occurred (ValidationException) when calling the DeleteRule operation:" \
            "Rule can't be deleted since it has targets." >&2; exit 254
        fi
        echo "$name" >> "$ST/rules-deleted" ;;
      *"ecs describe-services"*)
        if [ "$(grep -o 'service/coa3-dev-vkg-cluster/' <<< "$a" | wc -l)" -gt 10 ]; then
          echo "An error occurred (InvalidParameterException) when calling the DescribeServices operation:" \
            "service names can have at most 10 items." >&2; exit 254
        fi
        n=$(cat "$ST/describes" 2>/dev/null || echo 0); echo $((n + 1)) > "$ST/describes"
        case "$S" in
          vkg_warning) echo "PythonDeprecationWarning: Boto3 will no longer support Python 3.8" >&2 ;;
          vkg_throttled)  # the CLI's error text starts with a newline
            msg="An error occurred (ThrottlingException) when calling the DescribeServices operation"
            [ "$n" -eq 0 ] && { printf '\n%s: Rate exceeded\n' "$msg" >&2; exit 254; } ;;
          vkg_none) [ "$n" -eq 0 ] && { echo None; exit 0; } ;;
          vkg_clustergone)  # deleted between list-services and the wait
            echo "An error occurred (ClusterNotFoundException) when calling the DescribeServices operation" >&2
            exit 254 ;;
          vkg_clustermention)  # names the exception in its message, but is another error
            [ "$n" -eq 0 ] && { echo "An error occurred (AccessDeniedException) when calling the" \
              "DescribeServices operation: not authorized to map ClusterNotFoundException" >&2; exit 254; } ;;
          vkg_alwaysthrottled)
            echo "An error occurred (ThrottlingException) when calling the DescribeServices operation" >&2
            exit 254 ;;
          vkg_batchfail|vkg_batchnone)  # batch 1 (ns1-10) is drained; batch 2 (ns11) fails once, then drains
            [[ "$a" == *"/coa3-dev-vkg-ns1 "* ]] && { echo 0; exit 0; }
            b=$(cat "$ST/batch2" 2>/dev/null || echo 0); echo $((b + 1)) > "$ST/batch2"
            if [ "$b" -eq 0 ]; then
              [ "$S" = vkg_batchnone ] && { echo None; exit 0; }
              echo "An error occurred (ThrottlingException) when calling the DescribeServices operation" >&2
              exit 254
            fi
            [ "$b" -eq 1 ] && { echo 1; exit 0; } ;;
          vkg_drain)  # a poll starts with ns1's batch; nsK is active while poll <= its drain poll
            p=$(cat "$ST/polls" 2>/dev/null || echo 0)
            [[ "$a" == *"/coa3-dev-vkg-ns1 "* ]] && { p=$((p + 1)); echo "$p" > "$ST/polls"; }
            left=0
            for k in $(grep -o 'coa3-dev-vkg-ns[0-9]*' <<< "$a" | sed 's/.*ns//'); do
              if [ "$k" -le 10 ]; then d=$((k % 3)); elif [ "$k" -le 20 ]; then d=3; else d=1; fi
              [ "$p" -le "$d" ] && left=$((left + 1))
            done
            echo "$left"; exit 0 ;;
        esac
        echo 0 ;;
      *"servicediscovery list-namespaces"*) echo None ;;
      *"cloudformation list-stacks"*)
        case "$S" in
          listfail) echo "An error occurred (Throttling): Rate exceeded" >&2; exit 254 ;;
          sibling) stacks="coa3-dev-network:CREATE_COMPLETE coa3-dev-b-network:$FAKE_SIBLING_STATUS
            coa3-dev-b-sources:UPDATE_COMPLETE" ;;
          orphan) stacks="coa3-dev-network:CREATE_COMPLETE coa3-dev-old-structured:CREATE_COMPLETE" ;;
        esac
        for s in ${stacks:-}; do  # only the states --stack-status-filter asks for
          [[ "$a" == *" ${s#*:} "* ]] && printf '%s\t%s\n' "${s%%:*}" "${s#*:}"
        done ;;
      # What a stack keeps when it is deleted (scripts/lib/retained_resources.py), read
      # before anything is deleted. With FAKE_KEEPS_DATA the deployment keeps its data.
      *"cloudformation get-template"*"coa3-dev-storage"*)
        [ -n "${FAKE_KEEPS_DATA:-}" ] || gone coa3-dev-storage
        echo '{"Resources":{"NeptuneCluster":{"Type":"AWS::Neptune::DBCluster","DeletionPolicy":"RetainExceptOnCreate"},
          "AthenaResultsBucket":{"Type":"AWS::S3::Bucket","DeletionPolicy":"RetainExceptOnCreate"},
          "RuntimeSG":{"Type":"AWS::EC2::SecurityGroup","DeletionPolicy":"Retain"},
          "Role":{"Type":"AWS::IAM::Role"}}}' ;;
      # A table its stack deletes, still protected against deletion (FAKE_PROTECTED_TABLE:
      # "on", or "denied" when the caller may not change it): scripts/cn_data_protection.py --disable.
      *"cloudformation get-template"*"coa3-dev-authnz"*)
        [ -n "${FAKE_PROTECTED_TABLE:-}" ] || gone coa3-dev-authnz
        echo '{"Resources":{"Roles":{"Type":"AWS::DynamoDB::Table","DeletionPolicy":"Delete"}}}' ;;
      *"list-stack-resources"*"coa3-dev-authnz"*"--output json"*)
        echo '{"StackResourceSummaries":[{"LogicalResourceId":"Roles","PhysicalResourceId":"coa3-dev-roles"}]}' ;;
      *"dynamodb describe-table"*"coa3-dev-roles"*)
        if [ -f "$ST/table-unprotected" ]; then echo False; else echo True; fi ;;
      *"dynamodb update-table"*"coa3-dev-roles"*"--no-deletion-protection-enabled"*)
        [ "${FAKE_PROTECTED_TABLE:-}" = denied ] && denied UpdateTable
        touch "$ST/table-unprotected"; echo coa3-dev-roles ;;
      *"cloudformation get-template"*) gone template ;;
      *"list-stack-resources"*"coa3-dev-storage"*"--output json"*)
        echo '{"StackResourceSummaries":[
          {"LogicalResourceId":"NeptuneCluster","PhysicalResourceId":"coa3-dev-neptune"},
          {"LogicalResourceId":"AthenaResultsBucket","PhysicalResourceId":"coa3-dev-athena-results"},
          {"LogicalResourceId":"RuntimeSG","PhysicalResourceId":"sg-kept"},
          {"LogicalResourceId":"Role","PhysicalResourceId":"role-x"}]}' ;;
      *"describe-stack-events"*) echo "[]" ;;
      # Whether a stack is protected against deletion, read before anything is deleted.
      *"describe-stacks"*"EnableTerminationProtection"*)
        [ "$S" = protectdeny ] && denied DescribeStacks
        for s in ${FAKE_PROTECTED_STACKS:-}; do
          [[ "$a" == *"--stack-name $s "* ]] && { echo True; exit 0; }
        done
        echo False ;;
      *"describe-stacks"*"coa3-dev-mcp"*)
        if [ "$S" = ownerlive ]; then echo CREATE_COMPLETE
        elif [ -f "$ST/mcp-failed" ] && [ ! -f "$ST/mcp-fixed" ]; then echo DELETE_FAILED; else gone coa3-dev-mcp; fi ;;
      *"describe-stacks"*"coa3-dev-network"*)
        if [ "$S" = refused ]; then echo DELETE_FAILED  # left so by an earlier run
        elif [ "$S" = rerunfail ] || [ -f "$ST/network-gone" ]; then gone coa3-dev-network
        elif [ -f "$ST/network-deleting" ]; then echo DELETE_FAILED
        elif [ -f "$ST/network-slow" ]; then echo DELETE_IN_PROGRESS
        else echo CREATE_COMPLETE; fi ;;
      *"describe-stacks"*"coa3-dev-old-structured"*) echo CREATE_COMPLETE ;;
      *"describe-stacks"*"coa3-integ-aoss-inspect"*)  # tests/cdk's inspect stack, in the VPC
        case "$S" in
          inspect) [ -f "$ST/inspect-deleted" ] && gone inspect; echo CREATE_COMPLETE ;;
          inspectfail) echo DELETE_FAILED ;;
          inspectunknown) echo "An error occurred (Throttling) when calling DescribeStacks" >&2; exit 254 ;;
          inspectflaky)  # throttled once at step 5, then seen: it exists and was never deleted
            if [ -f "$ST/inspect-looked" ]; then echo CREATE_COMPLETE
            else touch "$ST/inspect-looked"; echo "An error occurred (Throttling)" >&2; exit 254; fi ;;
          *) gone inspect ;;
        esac ;;
      *"describe-stacks"*"coa3-dev-storage"*)
        [ "$S" = throttle ] && { echo "An error occurred (Throttling): Rate exceeded" >&2; exit 254; }
        [ "$S" = review ] && { echo REVIEW_IN_PROGRESS; exit 0; }
        gone coa3-dev-storage ;;
      *"describe-stacks"*) gone other ;;
      *"list-stack-resources"*"coa3-dev-mcp"*)
        if [ "$S" = retry ]; then
          if [ -f "$ST/retain1" ]; then echo "{\"StackResourceSummaries\":[$FAKE_SG_FAILURE]}"
          else echo "{\"StackResourceSummaries\":[$FAKE_RUNTIME_FAILURE]}"; fi
        else echo "{\"StackResourceSummaries\":[$FAKE_MCP_FAILURE]}"; fi ;;
      *"list-stack-resources"*"coa3-dev-network"*"AWS::EC2::VPC'"*)
        [ "$S" = gd_vpclookupfail ] && { echo "An error occurred (Throttling): Rate exceeded" >&2; exit 254; }
        case "$S" in
          imported|gd_imported|gd_vpcstack*|jwksorphan_novpc) echo None ;;
          lambda) echo vpc-from-stack ;;
          *) echo vpc-123 ;;
        esac ;;
      *"list-stack-resources"*"coa3-dev-network"*"$billable"*)
        if [ "$S" = natleft ]; then echo NatGateway1
        elif [ ! -f "$ST/network-deleting" ] && [ ! -f "$ST/network-gone" ]; then
          printf 'NatGateway1\tVpcEndpoint1\n'
        fi ;;
      *"list-stack-resources"*"coa3-dev-network"*"--output json"*)
        f=$FAKE_NETWORK_FAILURE  # lambdapinned: the Lambda ENI holds a network stack group until swept
        [ "$S" = lambdapinned ] && [ ! -f "$ST/lambda-eni-deleted" ] && f="$f,$FAKE_NETWORK_SG_FAILURE"
        echo "{\"StackResourceSummaries\":[$f]}" ;;
      *"list-stack-resources"*"coa3-dev-network"*"ConnectorSG"*) [ "$S" = glue_nosg ] || echo sg-connector ;;
      *"list-stack-resources"*"coa3-dev-network"*) printf 'AWS::EC2::VPC\tvpc-123\n' ;;
      *"delete-stack"*"coa3-integ-aoss-inspect"*) touch "$ST/inspect-deleted" ;;
      *"delete-stack"*"coa3-dev-mcp"*"--retain-resources"*)
        if [ "$S" = retry ] && [ ! -f "$ST/retain1" ]; then touch "$ST/retain1"; else touch "$ST/mcp-fixed"; fi ;;
      *"delete-stack"*"coa3-dev-network"*)
        case "$S" in
          clean|bucket|rerun|rerundeleting|onefail|sgnotfound|imported|sibling|listfail|enideny|foreign)
            touch "$ST/network-gone" ;;
          ownerlive|throttle|orphan|rerunsgfail|review|sgretry|otherenv|sgfailonce)
            touch "$ST/network-gone" ;;
          released) if [ -f "$ST/sgs-deleted" ]; then touch "$ST/network-gone"; else touch "$ST/network-deleting"; fi ;;
          inspect|inspectfail|inspectunknown|inspectflaky|vkg_*) touch "$ST/network-gone" ;;
          glue_held|glue_agentcore|glue_rolealias_sg) touch "$ST/network-deleting" ;;
          glue_*) touch "$ST/network-gone" ;;
          netslow) touch "$ST/network-slow" ;;
          refused) echo "An error occurred (ValidationError): Role is invalid or cannot be assumed" >&2; exit 254 ;;
          lambda)
            if [ -f "$ST/lambda-eni-deleted" ]; then touch "$ST/network-gone"; else touch "$ST/network-deleting"; fi ;;
          gd_imported|gd_vpcstack*) touch "$ST/network-gone" ;;  # GuardDuty's endpoint is in a VPC the stack does not own
          gd_vpcgone) touch "$ST/network-gone" ;;
          jwks*) touch "$ST/network-gone" ;;
          gd_*) if held || gd_blocks || [ "$S" = gd_foreign ]; then touch "$ST/network-deleting"
            else touch "$ST/network-gone"; fi ;;
          *) touch "$ST/network-deleting" ;;
        esac ;;
      *"s3 rm"*) touch "$ST/mcp-fixed" ;;
      # Whether a recorded kept resource is still there (retained_resources.py prune, at the end).
      # FAKE_KEPT_DELETED: the operator has deleted them since, with the commands the last run printed.
      *"neptune describe-db-clusters"*"coa3-dev-neptune"*|*"s3api head-bucket"*"coa3-dev-athena-results"*)
        if [ -n "${FAKE_KEPT_DELETED:-}" ]; then
          case "$a" in
            *neptune*) echo "An error occurred (DBClusterNotFoundFault): not found" >&2 ;;
            *) echo "An error occurred (404) when calling the HeadBucket operation: Not Found" >&2 ;;
          esac
          exit 254
        fi
        echo '{}' ;;
      # The one read after the stacks are gone: is the query trace table kept? Not in these runs.
      *"dynamodb describe-table"*"-query-traces"*)
        echo "An error occurred (ResourceNotFoundException) when calling the DescribeTable operation" >&2
        exit 254 ;;
      *) echo "UNHANDLED aws $a" >> "$ST/unhandled.log" ;;
    esac
    exit 0
    """
).lstrip()

# Fake pnpm: `pnpm --filter coa-infra exec cdk ls|destroy ...`.
_FAKE_PNPM = textwrap.dedent(
    r"""
    #!/usr/bin/env bash
    ST=$FAKE_STATE; echo "pnpm $* AWS_REGION=$AWS_REGION" >> "$ST/calls.log"; a="$*"
    if [[ "$a" == *"cdk ls"* ]]; then
      [ "$FAKE_SCENARIO" = synthfail ] && exit 1
      out=$(echo "$a" | sed -E 's/.*--output ([^ ]+).*/\1/'); mkdir -p "$out"
      printf '%s' '{"artifacts":{
        "coa3-dev-network":{"type":"aws:cloudformation:stack","environment":"aws://unknown-account/unknown-region"},
        "coa3-dev-mcp":{"type":"aws:cloudformation:stack","environment":"aws://unknown-account/unknown-region"},
        "coa3-dev-storage":{"type":"aws:cloudformation:stack","environment":"aws://unknown-account/unknown-region"}}}' \
        > "$out/manifest.json"
      exit 0
    fi
    if [[ "$a" == *"cdk destroy"* ]]; then
      [[ "$a" == *"coa3-dev-network"* ]] && { echo "network must wait for step 7" >&2; exit 9; }
      case "$FAKE_SCENARIO" in
        clean|lambda|imported|netfail|netpinned|heldnetfail|sgnotfound|natleft|refused|enideny|foreign) exit 0 ;;
        listfail|sibling|onefail|ownerlive|throttle) exit 0 ;;
        orphan|rerunsgfail|review|sgretry|netsgpinned|lambdapinned|released|otherenv) exit 0 ;;
        sgfailonce|foreigneni|netslow|inspect|inspectfail|inspectunknown|inspectflaky) exit 0 ;;
        glue_*|vkg_*|jwksorphan*) exit 0 ;;
        gd_step7) ;;  # the mcp stack fails with nothing to fix
        gd_*) exit 0 ;;
        rerunfail) exit 1 ;;
      esac
      if [ ! -f "$ST/mcp-fixed" ]; then touch "$ST/mcp-failed"; exit 1; fi
      exit 0
    fi
    """
).lstrip()


# Every `date +%s` moves the clock 30 seconds on, so a wait that never succeeds ends at once.
_FAKE_DATE = textwrap.dedent(
    r"""
    #!/usr/bin/env bash
    [ "${1:-}" = "+%s" ] || exec /bin/date "$@"
    step=30; [ "$FAKE_SCENARIO" = netslow ] && step=600  # its one wait runs to the end
    n=$(cat "$FAKE_STATE/clock" 2>/dev/null || echo 0); echo $((n + step)) > "$FAKE_STATE/clock"
    echo $(( $(/bin/date +%s) + n ))
    """
).lstrip()


def _run(tmp_path: Path, scenario: str, **extra_env: str) -> tuple[int, str, str]:
    bin_dir = tmp_path / "bin"
    state = tmp_path / "state"  # kept between runs on one tmp_path: the second is a re-run
    bin_dir.mkdir(exist_ok=True)
    state.mkdir(exist_ok=True)
    (state / "calls.log").unlink(missing_ok=True)
    fakes = (
        ("aws", _FAKE_AWS),
        ("pnpm", _FAKE_PNPM),
        ("sleep", "#!/usr/bin/env bash\n/bin/sleep 0.01\n"),
        ("date", _FAKE_DATE),
    )
    for name, body in fakes:
        path = bin_dir / name
        path.write_text(body)
        path.chmod(0o755)
    # The caller's own deployment settings must not leak into the scenario.
    env = {k: v for k, v in os.environ.items() if not k.startswith(("SCL_", "AWS_", "CDK_"))}
    env.update(
        {
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "FAKE_SCENARIO": scenario,
            "FAKE_STATE": str(state),
            "FAKE_MCP_FAILURE": _MCP_FAILURES.get(scenario, ""),
            "FAKE_NETWORK_FAILURE": _NETWORK_FAILURES.get(scenario, _SUBNET),
            "FAKE_SG_FAILURE": _SG,
            "FAKE_NETWORK_SG_FAILURE": _NETWORK_SG,
            "FAKE_SIBLING_STATUS": "UPDATE_COMPLETE",
            "FAKE_RUNTIME_FAILURE": _RUNTIME,
            "SCL_DESTROY_YES": "1",
            "AWS_REGION": "us-east-1",
            "SCL_PREFIX": PREFIX,  # the deployment is named: there is no default (test_script_targets.py)
            # Where the script records what the deployment keeps: never this host's own state directory.
            "SCL_RETAINED_RECORD_DIR": str(tmp_path / "retained"),
            **extra_env,
        }
    )
    proc = subprocess.run(
        ["bash", str(_SCRIPT), "dev"],
        cwd=_REPO,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    calls = (state / "calls.log").read_text() if (state / "calls.log").exists() else ""
    unhandled = state / "unhandled.log"
    assert not unhandled.exists(), unhandled.read_text()
    return proc.returncode, proc.stdout + proc.stderr, calls


def test_clean_teardown_deletes_network_last_and_exits_zero(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "clean")
    assert code == 0, output
    assert "--exclusively" in calls
    assert calls.index("cdk destroy") < calls.index("delete-stack --stack-name coa3-dev-network")
    assert "AWS_REGION=us-east-1" in calls
    assert "delete-security-group --group-id sg-serve" in calls
    assert "delete-security-group --group-id sg-mcp" in calls
    # What the identity provider leaves behind is looked for once the stacks are gone.
    leftovers = calls.index(
        "secretsmanager list-secrets --region us-east-1 --filters Key=name,Values=coa3-dev-idp/users/"
    )
    assert calls.index("delete-stack --stack-name coa3-dev-network") < leftovers
    assert "ssm get-parameter --region us-east-1 --name /coa3/config" in calls
    assert "All coa3-dev stacks deleted." in output and "/coa3/config REMAINS" not in output


def test_cdk_destroys_the_app_synthesized_for_this_deployment(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "clean", SCL_PREFIX="coa3")
    assert code == 0, output
    # The app does not synthesize without a model gateway or the environment's addresses; destroy
    # passes stand-ins for them.
    stand_ins = (
        "--context llm_base_url=https://not-needed-for-destroy.invalid/v1 --context llm_api_key_secret_arn="
        "arn:aws:secretsmanager:us-east-1:000000000000:secret:not-needed-for-destroy "
        "--context entry_eip_allocation_id=eipalloc-00000000 --context entry_ip_address=192.0.2.1 "
        "--context launchpad_origin=https://192.0.2.2:8443"
    )
    listed = rf"cdk ls --context env=dev --context resource_prefix=coa3 {re.escape(stand_ins)} --output (\S+)"
    synth = re.search(listed, calls)
    assert synth, calls
    assert f"--app {synth.group(1)} --force" in calls


def test_cdk_runs_in_the_region_the_script_resolved(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "clean", AWS_REGION="", CDK_DEFAULT_REGION="eu-west-1")
    assert code == 0, output
    cdk_calls = [line for line in calls.splitlines() if line.startswith("pnpm ")]
    assert cdk_calls, calls
    assert all(line.endswith("AWS_REGION=eu-west-1") for line in cdk_calls), cdk_calls


def test_pointers_to_another_envs_runtimes_are_left_alone(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "otherenv")
    assert code == 0, output
    assert "delete-agent-runtime" not in calls
    assert "coa3_dev_b_context_manager-AAA, not a Runtime of this deployment" in output


def test_a_failing_synth_stops_the_run_before_anything_is_deleted(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "synthfail")
    assert code == 1, output
    assert "cdk synth failed" in output
    assert "delete-agent-runtime" not in calls


def test_a_failed_runtime_group_lookup_in_step_1_is_looked_up_again(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "sgfailonce")
    assert code == 0, output
    assert "delete-security-group --group-id sg-mcp" in calls


def test_pinned_security_group_is_retained_and_teardown_deferred(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "pinned")
    assert code == 3, output
    assert "--retain-resources McpSGB45EC69C" in calls
    assert "delete-stack --stack-name coa3-dev-network" in calls  # NAT gateway and endpoints go now
    assert "Teardown deferred" in output
    assert "aws ec2 delete-security-group --region us-east-1 --group-id sg-mcp" in output


def test_eni_wait_starts_only_after_the_nat_gateway_and_endpoints_are_deleted(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "wait", SCL_ENI_WAIT_MAX_SECONDS="1")
    assert code == 3, output
    assert "Waiting up to 1s" in output
    eni_lookup = "describe-network-interfaces --region us-east-1 --filters Name=group-id"
    assert calls.index("delete-stack --stack-name coa3-dev-network") < calls.rindex(eni_lookup)


def test_one_run_wait_finishes_once_aws_releases_the_enis(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "released", SCL_ENI_WAIT_MAX_SECONDS="32400")
    assert code == 0, output
    assert "delete-security-group --group-id sg-mcp" in calls
    assert calls.count("delete-stack --stack-name coa3-dev-network") == 2


def test_runtime_still_deleting_is_retained(tmp_path: Path) -> None:
    # Its status cannot be read either: only step 1's record says it is going.
    code, output, calls = _run(tmp_path, "runtime")
    assert code == 3, output
    assert "--retain-resources McpRuntimeC9F015E5" in calls


def test_retained_runtime_then_pinned_group_is_retained_too(tmp_path: Path) -> None:
    # With the Runtime out of the way, CloudFormation reaches the security group
    # AgentCore still holds: the stack must be deleted again, not given up on.
    code, output, calls = _run(tmp_path, "retry")
    assert code == 3, output
    assert "--retain-resources McpRuntimeC9F015E5 McpSGB45EC69C" in calls


def test_runtime_deleted_by_an_earlier_run_is_retained(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "rerun")
    assert code == 0, output
    assert "--retain-resources McpRuntimeC9F015E5" in calls


def test_runtime_an_earlier_run_left_deleting_is_retained(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "rerundeleting")
    assert code == 0, output
    assert "--retain-resources McpRuntimeC9F015E5" in calls


def test_only_the_groups_of_deleted_runtimes_get_the_deletion_time(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "onefail")
    assert code == 0, output
    assert "create-tags --region us-east-1 --resources sg-mcp" in calls
    assert "create-tags --region us-east-1 --resources sg-serve" not in calls


def test_a_failed_stack_with_nothing_to_fix_stops_after_one_pass(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "nofailed")
    assert code == 1, output
    assert calls.count("cdk destroy") == 1


def test_refilled_access_log_bucket_is_emptied_and_retried(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "bucket")
    assert code == 0, output
    assert "s3 rm s3://coa3-dev-sources-logs --recursive" in calls
    assert "--retain-resources" not in calls


def test_unknown_failure_stops_without_retaining(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "unknown")
    assert code == 1, output
    assert "does not handle" in output
    assert "--retain-resources" not in calls
    assert "delete-stack --stack-name coa3-dev-network" not in calls


_NOT_AGENTCORE = "not only because of AgentCore's ENIs"


# Exit 3 only while AgentCore's own ENIs hold what is left: anything else is a failure,
# reported as itself.
@pytest.mark.parametrize(
    ("scenario", "marker"),
    [
        ("netfail", _NOT_AGENTCORE),  # the network stack failed on something no ENI holds
        ("netpinned", _NOT_AGENTCORE),  # dependencies with no AgentCore ENI left to explain them
        ("netsgpinned", _NOT_AGENTCORE),  # one of the network stack's own groups is held
        ("heldnetfail", _NOT_AGENTCORE),  # AgentCore holds the subnets, but the namespace failed too
        ("natleft", _NOT_AGENTCORE),  # the NAT gateway is still there
        ("refused", "delete-stack failed for coa3-dev-network"),
        ("enideny", "Could not look up the ENIs of"),
        ("foreign", "ENIs other than AgentCore's hold"),
        ("rerunfail", "The teardown did not finish"),  # cdk destroy failed with the network stack gone
        ("listfail", "Could not list the stacks under coa3-dev-"),  # while AgentCore holds the groups
        ("throttle", "Could not look up everything"),  # likewise, at verification
        ("rerunsgfail", "Could not look up the runtime security groups"),
        ("orphan", "coa3-dev-old-structured"),  # a stack the app no longer synthesizes
        ("rtfailed", "does not handle"),  # a Runtime whose delete failed is not left out
        ("foreigneni", "eni-foreign"),  # an ENI in the VPC that is not AgentCore's
        ("netslow", "is still DELETE_IN_PROGRESS"),  # the network stack outlasts the wait
    ],
)
def test_anything_else_holding_the_rest_is_a_failure_not_deferred(tmp_path: Path, scenario: str, marker: str) -> None:
    code, output, _ = _run(tmp_path, scenario)
    assert code == 1, output
    assert marker in output
    assert "Teardown deferred" not in output
    assert "unbound variable" not in output


def test_a_change_set_only_stack_is_not_a_leftover(tmp_path: Path) -> None:
    code, output, _ = _run(tmp_path, "review")
    assert code == 0, output


def test_a_runtime_group_that_is_still_settling_is_deleted_on_a_retry(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "sgretry")
    assert code == 0, output
    assert calls.count("delete-security-group --group-id sg-mcp") == 2


def test_a_malformed_wait_stops_the_run_before_anything_is_deleted(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "clean", SCL_INSPECT_DELETE_WAIT_MAX_SECONDS="30m")
    assert code == 1, output
    assert "must be a whole number" in output
    assert "delete-agent-runtime" not in calls


def test_detached_lambda_enis_are_swept_before_the_network_stack(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "lambda")
    assert code == 0, output
    assert "Name=vpc-id,Values=vpc-from-stack" in calls
    assert "lambda get-function --function-name coa3-dev-old-fn" in calls
    assert calls.index("delete-network-interface") < calls.index("delete-stack --stack-name coa3-dev-network")


_GD_FLAG = {"SCL_DESTROY_DELETE_GUARDDUTY_ENDPOINT": "1"}
_GD_DELETE_ENDPOINT = "delete-vpc-endpoints --region us-east-1 --vpc-endpoint-ids vpce-gd"
_GD_DELETE_SG = "delete-security-group --region us-east-1 --group-id sg-gd"


def test_guardduty_endpoint_in_our_vpc_is_deleted_when_asked(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "gd_flag", **_GD_FLAG)
    assert code == 0, output
    assert "Name=vpc-id,Values=vpc-123 Name=service-name,Values=com.amazonaws.us-east-1.guardduty-data" in calls
    # Endpoint, then its group, then the stack.
    assert calls.index(_GD_DELETE_ENDPOINT) < calls.index(_GD_DELETE_SG)
    assert calls.index(_GD_DELETE_SG) < calls.index("delete-stack --stack-name coa3-dev-network")
    assert "Deleted GuardDuty's endpoint vpce-gd" in output


def test_guardduty_endpoint_without_the_flag_fails_with_the_ids_and_the_flag(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "gd_noflag")
    assert code == 1, output
    assert "delete-vpc-endpoints" not in calls
    assert _GD_DELETE_SG not in calls
    assert "delete-stack --stack-name coa3-dev-network" in calls  # the NAT gateway and endpoints still go
    assert (
        "GuardDuty Runtime Monitoring left endpoint vpce-gd and security group sg-gd in vpc-123, outside CloudFormation"
        in output
    )
    assert "SCL_DESTROY_DELETE_GUARDDUTY_ENDPOINT=1 SCL_PREFIX=coa3" in output
    assert "aws ec2 delete-vpc-endpoints --region us-east-1 --vpc-endpoint-ids vpce-gd" in output
    assert "aws ec2 delete-security-group --region us-east-1 --group-id sg-gd" in output
    assert "disable GuardDuty Runtime Monitoring" in output
    assert "Teardown deferred" not in output
    assert output.count("GuardDuty Runtime Monitoring left endpoint") == 1  # reported once, at the end


@pytest.mark.parametrize(("scenario", "rerun_code"), [("gd_noflag", 0), ("gd_heldnoflag", 3)])
def test_guardduty_printed_commands_then_a_rerun_finish_the_teardown(
    tmp_path: Path, scenario: str, rerun_code: int
) -> None:
    code, output, _ = _run(tmp_path, scenario)
    assert code == 1, output
    printed = [line.removeprefix("ERROR:   ") for line in output.splitlines() if line.startswith("ERROR:   ")]
    manual = [cmd for cmd in printed if cmd.startswith(("aws ", "while aws "))]
    assert manual == [
        "aws ec2 delete-vpc-endpoints --region us-east-1 --vpc-endpoint-ids vpce-gd",
        "while aws ec2 describe-vpc-endpoints --region us-east-1 --vpc-endpoint-ids vpce-gd"
        " --query 'VpcEndpoints[].State' --output text 2>/dev/null | grep -qv deleted; do sleep 15; done",
        "aws ec2 delete-security-group --region us-east-1 --group-id sg-gd",
    ]
    assert "SCL_PREFIX=coa3 AWS_REGION=us-east-1 ./scripts/destroy.sh dev" in printed
    env = {**os.environ, "PATH": f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}"}
    env.update(FAKE_SCENARIO=scenario, FAKE_STATE=str(tmp_path / "state"))
    for cmd in manual:  # as an operator would paste them
        subprocess.run(["bash", "-c", cmd], env=env, check=True, timeout=30)
    code, output, calls = _run(tmp_path, scenario)  # still without the flag
    assert code == rerun_code, output
    assert "GuardDuty Runtime Monitoring left" not in output


def test_guardduty_endpoint_deleted_while_agentcore_still_holds_the_vpc_defers(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "gd_held", **_GD_FLAG)
    assert code == 3, output
    assert _GD_DELETE_ENDPOINT in calls
    assert "Teardown deferred" in output


@pytest.mark.parametrize("scenario", ["gd_heldnoflag", "gd_sgonly"])
def test_guardduty_leftovers_are_never_deferred(tmp_path: Path, scenario: str) -> None:
    # gd_sgonly: the group holds the VPC without an ENI, which reads like AgentCore's hold.
    code, output, _ = _run(tmp_path, scenario)
    assert code == 1, output
    assert "Teardown deferred" not in output
    assert "SCL_DESTROY_DELETE_GUARDDUTY_ENDPOINT=1" in output


def test_guardduty_endpoint_put_back_on_a_retry_is_deleted_again(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "gd_recreated", SCL_ENI_WAIT_MAX_SECONDS="1", **_GD_FLAG)
    assert code == 3, output
    assert f"{_GD_DELETE_ENDPOINT} --query" in calls
    assert "delete-vpc-endpoints --region us-east-1 --vpc-endpoint-ids vpce-gd2" in calls


def test_guardduty_is_left_alone_in_an_imported_vpc(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "gd_imported", **_IMPORTED_VPC, **_GD_FLAG)
    assert code == 0, output
    assert "describe-vpc-endpoints" not in calls
    assert "sg-gd" not in calls


@pytest.mark.parametrize("scenario", ["gd_othervpc", "gd_forged", "gd_sgname"])
def test_only_guardduty_resources_of_our_vpc_are_deleted(tmp_path: Path, scenario: str) -> None:
    # Another VPC's endpoint, a GuardDutyManaged tag on another service, a group of another name.
    code, output, calls = _run(tmp_path, scenario, **_GD_FLAG)
    assert code == 0, output
    assert "delete-vpc-endpoints" not in calls
    assert "delete-security-group --region us-east-1 --group-id sg-gd" not in calls


@pytest.mark.parametrize(
    ("scenario", "reason"),
    [
        ("gd_foreign", "other ENIs are still in the VPC: eni-foreign"),
        ("gd_shared", "subnet subnet-2 is shared through AWS RAM"),
        ("gd_vpcowner", "vpc-123 belongs to account 999999999999"),
        ("gd_untagged", "vpce-gd look like GuardDuty's but are not tagged GuardDutyManaged=true"),
        ("gd_otherowner", "vpce-gd look like GuardDuty's but are not tagged GuardDutyManaged=true in this account"),
        ("gd_otherac", "other ENIs are still in the VPC: eni-ac-other"),  # another deployment's AgentCore ENI
    ],
)
def test_guardduty_endpoint_others_may_use_is_not_deleted(tmp_path: Path, scenario: str, reason: str) -> None:
    code, output, calls = _run(tmp_path, scenario, **_GD_FLAG)
    assert code == 1, output
    assert "delete-vpc-endpoints" not in calls
    assert _GD_DELETE_SG not in calls
    assert reason in output


@pytest.mark.parametrize(
    ("scenario", "reason"),
    [
        ("gd_subnetfail", "could not list its subnets"),
        ("gd_ramfail", "could not check for RAM-shared subnets"),
        ("gd_stackfail", "could not list coa3-dev-network"),
    ],
)
def test_guardduty_check_that_fails_refuses_the_delete(tmp_path: Path, scenario: str, reason: str) -> None:
    code, output, calls = _run(tmp_path, scenario, **_GD_FLAG)
    assert code == 1, output
    assert "delete-vpc-endpoints" not in calls
    assert reason in output


def test_guardduty_ram_shared_subnet_at_a_page_boundary_is_found(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "gd_rampaged", **_GD_FLAG)
    assert code == 1, output
    assert "delete-vpc-endpoints" not in calls
    assert "subnet subnet-2 is shared through AWS RAM" in output


def test_guardduty_network_stack_endpoint_at_a_page_boundary_is_not_foreign(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "gd_stackpaged", **_GD_FLAG)
    assert code == 0, output
    # Before the first delete-stack: the network stack's ENIs are still there, unlike on the retry.
    assert calls.index(_GD_DELETE_ENDPOINT) < calls.index("delete-stack --stack-name coa3-dev-network")


def test_guardduty_refusal_that_clears_is_deleted_on_the_retry(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "gd_transient", **_GD_FLAG)
    assert code == 0, output
    first, second = (m.start() for m in re.finditer("delete-stack --stack-name coa3-dev-network", calls))
    assert first < calls.index(_GD_DELETE_ENDPOINT) < second


def test_guardduty_lookup_denied_names_the_api_not_the_delete_permissions(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "gd_ramdeny", **_GD_FLAG)
    assert code == 1, output
    assert "delete-vpc-endpoints" not in calls
    assert "An IAM policy or SCP denies ram:ListResources" in output
    assert "ec2:DeleteVpcEndpoints" not in output


def test_guardduty_lookup_failure_with_nothing_found_fails_without_the_disable_advice(tmp_path: Path) -> None:
    code, output, _ = _run(tmp_path, "gd_lookupfail", **_GD_FLAG)
    assert code == 1, output
    assert "Could not look up GuardDuty's endpoint in vpc-123" in output
    assert "disable GuardDuty Runtime Monitoring" not in output


def test_guardduty_endpoint_lookup_denied_fails_without_deferring(tmp_path: Path) -> None:
    code, output, _ = _run(tmp_path, "gd_epdeny", **_GD_FLAG)
    assert code == 1, output
    assert "Could not look up GuardDuty's endpoint in vpc-123" in output
    assert "An IAM policy or SCP denies ec2:DescribeVpcEndpoints" in output
    assert "Teardown deferred" not in output


def test_network_vpc_lookup_failure_fails_instead_of_deferring(tmp_path: Path) -> None:
    # Without its VPC, the sweep cannot see GuardDuty's group, which holds the VPC like AgentCore's ENIs.
    code, output, _ = _run(tmp_path, "gd_vpclookupfail", **_GD_FLAG)
    assert code == 1, output
    assert "Could not look up the network stack's VPC" in output
    assert "Teardown deferred" not in output


def test_guardduty_vpc_already_gone_is_not_an_error(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "gd_vpcgone", **_GD_FLAG)
    assert code == 0, output
    assert "delete-vpc-endpoints" not in calls
    assert "GuardDuty Runtime Monitoring left" not in output
    assert "Could not look up" not in output


def test_guardduty_endpoint_delete_refused_in_unsuccessful_fails(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "gd_unsuccessful", **_GD_FLAG)
    assert code == 1, output
    assert "Could not delete GuardDuty's endpoint vpce-gd: vpce-gd\tOperationNotPermitted" in output
    assert _GD_DELETE_SG not in calls
    assert "An IAM policy or SCP denies" not in output


def test_guardduty_delete_denied_fails_at_once_with_a_hint(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "gd_denied", **_GD_FLAG)
    assert code == 1, output
    assert calls.count("delete-vpc-endpoints") == 1  # once per sweep, no retry loop
    assert "An IAM policy or SCP denies it" in output
    assert "Teardown deferred" not in output


def test_guardduty_endpoint_slower_than_the_wait_fails(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "gd_slow", **_GD_FLAG)
    assert code == 1, output
    assert "vpce-gd was still being deleted after 600s" in output
    assert _GD_DELETE_SG not in calls


def test_guardduty_group_still_settling_is_deleted_on_a_retry(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "gd_sgretry", **_GD_FLAG)
    assert code == 0, output
    assert calls.count(_GD_DELETE_SG) == 2


def test_guardduty_sweep_waits_for_step_7(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "gd_step7", **_GD_FLAG)
    assert code == 1, output
    assert "describe-vpc-endpoints" not in calls


# ── the VPC a deployment was handed, owned by another stack of ours (SCL_DESTROY_VPC_STACK) ──
# The network stack owns no VPC there, so GuardDuty's endpoint and group block not its deletion
# but that of the stack that owns the VPC. Named and recognized, that VPC gets the same sweep.

_VPC_STACK = {"SCL_DESTROY_VPC_STACK": "lpcoa-dev-vpc"}
_GD_LOOKUP = "Name=vpc-id,Values=vpc-123 Name=service-name,Values=com.amazonaws.us-east-1.guardduty-data"
_VPC_STACK_RERUN = "SCL_DESTROY_VPC_STACK=lpcoa-dev-vpc SCL_VPC_ID=vpc-123 SCL_PREFIX=coa3 AWS_REGION=us-east-1"


def test_guardduty_in_the_vpc_stacks_vpc_is_deleted_when_asked(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "gd_vpcstack", **_VPC_STACK, **_GD_FLAG)
    assert code == 0, output
    assert "Looking for what GuardDuty left in vpc-123, the VPC of lpcoa-dev-vpc" in output
    assert _GD_LOOKUP in calls
    # After the network stack, whose deletion they do not block; endpoint, then its group.
    assert calls.index("delete-stack --stack-name coa3-dev-network") < calls.index(_GD_DELETE_ENDPOINT)
    assert calls.index(_GD_DELETE_ENDPOINT) < calls.index(_GD_DELETE_SG)
    assert "Deleted GuardDuty's endpoint vpce-gd" in output and "Deleted GuardDuty's security group sg-gd" in output
    # The NAT gateway and endpoints of the stack that owns the VPC are not somebody else's.
    assert "list-stack-resources --stack-name lpcoa-dev-vpc --region us-east-1 --query StackResourceSummaries[]" in calls
    # Nothing but GuardDuty's two resources is deleted in that VPC, and never the stack or the VPC.
    assert "delete-stack --stack-name lpcoa-dev-vpc" not in calls
    assert "delete-vpc " not in calls and "delete-subnet" not in calls


def test_without_the_variable_nothing_is_looked_for_in_a_vpc_the_network_stack_does_not_own(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "gd_vpcstack", **_GD_FLAG)
    assert code == 0, output
    assert "describe-vpc-endpoints" not in calls and "sg-gd" not in calls
    assert "lpcoa-dev-vpc" not in calls
    assert "SCL_DESTROY_VPC_STACK" not in output


@pytest.mark.parametrize(
    ("scenario", "reason"),
    [
        ("gd_vpcstack_othervpc", "its VPC vpc-999 is not the VPC this deployment is recorded in (vpc-123)"),
        ("gd_vpcstack_novpc", "lpcoa-dev-vpc has no VPC among its resources"),
        ("gd_vpcstack_twovpcs", "lpcoa-dev-vpc has more than one VPC (vpc-123 vpc-999)"),
        ("gd_vpcstack_nostack", "there is no stack lpcoa-dev-vpc in us-east-1"),
        ("gd_vpcstack_denied", "could not list the resources of lpcoa-dev-vpc"),
    ],
)
def test_a_vpc_stack_that_is_not_recognized_is_not_looked_into_and_the_reason_is_said(
    tmp_path: Path, scenario: str, reason: str
) -> None:
    code, output, calls = _run(tmp_path, scenario, **_VPC_STACK, **_GD_FLAG)
    assert code == 0, output
    assert "describe-vpc-endpoints" not in calls and "sg-gd" not in calls
    assert "delete-vpc-endpoints" not in calls
    assert "SCL_DESTROY_VPC_STACK=lpcoa-dev-vpc: not looking for GuardDuty's resources in a VPC, because" in output
    assert reason in output


def test_the_variable_changes_nothing_for_a_network_stack_that_owns_its_vpc(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "gd_flag", **_VPC_STACK, **_GD_FLAG)
    assert code == 0, output
    # The network stack's own VPC is swept as ever, before the stack is deleted.
    assert calls.index(_GD_DELETE_ENDPOINT) < calls.index("delete-stack --stack-name coa3-dev-network")
    assert "--stack-name lpcoa-dev-vpc" not in calls
    assert "because coa3-dev-network owns this deployment's VPC (vpc-123) itself" in output


def test_guardduty_stays_in_the_vpc_stacks_vpc_while_another_host_is_in_it(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "gd_vpcstack_host", **_VPC_STACK, **_GD_FLAG)
    assert code == 1, output
    assert "delete-vpc-endpoints" not in calls and _GD_DELETE_SG not in calls
    assert "delete-stack --stack-name coa3-dev-network" in calls  # the deployment's own stacks still go
    assert "left endpoint vpce-gd and security group sg-gd in vpc-123, outside CloudFormation" in output
    assert "other ENIs are still in the VPC: eni-host" in output
    assert "lpcoa-dev-vpc cannot be deleted while they are in its VPC" in output
    # How to come back, once that host is gone: the network stack's parameter is gone by then.
    assert f"{_VPC_STACK_RERUN} ./scripts/destroy.sh dev" in output


def test_a_rerun_finds_the_vpc_stacks_vpc_by_the_vpc_id_once_the_network_stack_is_gone(tmp_path: Path) -> None:
    code, output, _ = _run(tmp_path, "gd_vpcstack_host", **_VPC_STACK, **_GD_FLAG)
    assert code == 1, output
    (tmp_path / "state" / "host-gone").touch()  # the other component's stack was deleted in between

    # Without the VPC's ID nothing says which VPC the deployment was in: the stack is not recognized.
    code, output, calls = _run(tmp_path, "gd_vpcstack_host", **_VPC_STACK, **_GD_FLAG)
    assert code == 0, output
    assert "delete-vpc-endpoints" not in calls
    assert "/coa3/dev/network/vpc-id is gone and SCL_VPC_ID is not set" in output

    # Another VPC's ID does not make it this deployment's.
    code, output, calls = _run(tmp_path, "gd_vpcstack_host", SCL_VPC_ID="vpc-999", **_VPC_STACK, **_GD_FLAG)
    assert code == 0, output
    assert "delete-vpc-endpoints" not in calls
    assert "its VPC vpc-123 is not the VPC this deployment is recorded in (vpc-999)" in output

    code, output, calls = _run(tmp_path, "gd_vpcstack_host", SCL_VPC_ID="vpc-123", **_VPC_STACK, **_GD_FLAG)
    assert code == 0, output
    assert _GD_DELETE_ENDPOINT in calls and _GD_DELETE_SG in calls
    assert "GuardDuty Runtime Monitoring left" not in output


def test_guardduty_in_the_vpc_stacks_vpc_without_the_flag_fails_with_the_command_to_come_back(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "gd_vpcstack", **_VPC_STACK)
    assert code == 1, output
    assert "delete-vpc-endpoints" not in calls
    assert f"SCL_DESTROY_DELETE_GUARDDUTY_ENDPOINT=1 {_VPC_STACK_RERUN} ./scripts/destroy.sh dev" in output
    assert "aws ec2 delete-vpc-endpoints --region us-east-1 --vpc-endpoint-ids vpce-gd" in output
    assert output.count("GuardDuty Runtime Monitoring left endpoint") == 1


@pytest.mark.parametrize("name", ["lpcoa dev", "-vpc", "a;b", "$(x)"])
def test_a_vpc_stack_name_that_is_not_a_stack_name_stops_the_run_before_anything_is_read(
    tmp_path: Path, name: str
) -> None:
    code, output, calls = _run(tmp_path, "gd_vpcstack", SCL_DESTROY_VPC_STACK=name)
    assert code == 1, output
    assert "SCL_DESTROY_VPC_STACK must be a stack name" in output
    assert "cdk" not in calls and "delete" not in calls


def test_the_synth_that_lists_the_stacks_is_not_told_whose_vpc_they_are_in(tmp_path: Path) -> None:
    """Destroy needs none of the variables that describe a VPC: it lists and deletes stacks."""
    code, output, calls = _run(tmp_path, "gd_vpcstack", SCL_VPC_ID="vpc-123", **_VPC_STACK, **_GD_FLAG)
    assert code == 0, output
    synth = next(line for line in calls.splitlines() if "cdk ls" in line)
    assert "vpc_id" not in synth and "execute_api_vpc_endpoint_id" not in synth
    assert "CDK context:" in output and "vpc_id" not in output


@pytest.mark.parametrize("sibling_network", ["UPDATE_COMPLETE", "UPDATE_IN_PROGRESS"])
def test_stacks_of_a_sibling_deployment_are_left_alone_and_not_reported(tmp_path: Path, sibling_network: str) -> None:
    code, output, calls = _run(tmp_path, "sibling", FAKE_SIBLING_STATUS=sibling_network)
    assert code == 0, output
    assert "coa3-dev-b-" not in output
    assert "--stack-name coa3-dev-b-" not in calls


_GLUE_OURS = "coa3devds_0123456789abcdef"
_GLUE_ARN = f"arn:aws:glue:us-east-1:123456789012:connection/{_GLUE_OURS}"
_GLUE_CATALOG = f'{{"Catalog":{{"Id":"123456789012:{_GLUE_OURS}"}}}}'


def test_no_federated_glue_connection_leaves_glue_alone(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "clean")
    assert code == 0, output
    assert "No federated Glue connections of this deployment (coa3devds_*)" in output
    assert "glue delete-" not in calls
    assert "deregister-resource" not in calls


def test_a_leftover_federated_connection_is_deleted_before_cdk_destroy(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "glue_one")
    assert code == 0, output
    assert f"Deleted federated Glue connection {_GLUE_OURS}" in output
    # The order of the API's own source delete (cleanup_federated_resources).
    steps = [
        f"glue delete-catalog --catalog-id {_GLUE_OURS}",
        f"lakeformation deregister-resource --resource-arn {_GLUE_ARN}",
        f"glue delete-connection --connection-name {_GLUE_OURS}",
        "cdk destroy",
    ]
    positions = [calls.index(step) for step in steps]
    assert positions == sorted(positions), calls


def test_a_rerun_after_the_glue_sweep_deletes_nothing_more(tmp_path: Path) -> None:
    _run(tmp_path, "glue_one")
    code, output, calls = _run(tmp_path, "glue_one")
    assert code == 0, output
    assert "glue delete-" not in calls
    assert "No federated Glue connections of this deployment" in output


def test_only_this_deployments_federated_connections_are_deleted(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "glue_several")
    assert code == 0, output
    deleted = re.findall(r"glue delete-connection --connection-name (\S+)", calls)
    assert sorted(deleted) == sorted([_GLUE_OURS, "coa3devds_fedcba9876543210", "coa3devds_00112233445566aa"])
    # Same name shape, another deployment's role: "COA3"/"dev" and "coa3"/"d-ev" alias "coa3"/"dev".
    assert "its role is arn:aws:iam::123456789012:role/COA3-dev-federated-catalog-role" in output
    assert "its role is arn:aws:iam::123456789012:role/coa3-d-ev-federated-catalog-role" in output
    assert "Leaving Glue connection coa3devds_dddddddddddddddd: it does not use" in output
    assert "coa3dev1ds_" not in output  # a sibling env's ("dev-1") is not even named like ours
    assert "Glue connection demo-pg is not this deployment's but uses its connector security group" in output
    assert "Federated catalogs left" not in output  # the aliases' catalogs are theirs


_CREATOR = "coa3-dev-sources-federation-provisioner"


def _creator_requests(tmp_path: Path) -> list[dict]:
    """What each call to the creator carried, in order."""
    log = tmp_path / "state" / "creator-requests"
    return [json.loads(line) for line in log.read_text().splitlines() if line] if log.exists() else []


def test_the_creator_deletes_the_federated_resources_while_its_stack_still_exists(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "glue_fn_one")
    assert code == 0, output
    assert _creator_requests(tmp_path) == [
        {"action": "teardown_federated", "names": [_GLUE_OURS], "nativeGrants": True}
    ]
    # Nothing is tried as the operator: no DROP is needed, and no data lake administrator.
    for operators in ("glue delete-catalog", "glue delete-connection", "lakeformation grant-permissions"):
        assert operators not in calls
    assert calls.index(f"lambda invoke --function-name {_CREATOR}") < calls.index("cdk destroy")
    assert f"{_GLUE_OURS}: its creator deleted the catalog, the registration and the connection" in output


def test_a_deployment_without_database_sources_still_has_its_native_grants_taken_back(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "clean")
    assert code == 0, output
    assert _creator_requests(tmp_path) == [{"action": "teardown_federated", "names": [], "nativeGrants": True}]
    assert calls.index(f"lambda invoke --function-name {_CREATOR}") < calls.index("cdk destroy")


def test_native_grants_the_creator_revoked_are_reported(tmp_path: Path) -> None:
    code, output, _ = _run(tmp_path, "glue_fn_native")
    assert code == 0, output
    assert "revoked the query role's Lake Formation grant on the Glue database sales" in output
    assert "revoked the query role's Lake Formation grant on the Glue database ops" in output


def test_the_creator_is_asked_for_ten_names_at_a_time_and_for_the_grants_once(tmp_path: Path) -> None:
    code, output, _ = _run(tmp_path, "glue_fn_many")
    assert code == 0, output
    requests = _creator_requests(tmp_path)
    assert [(len(r["names"]), r["nativeGrants"]) for r in requests] == [(10, False), (2, True)]
    assert len({name for r in requests for name in r["names"]}) == 12


def test_only_this_deployments_connections_are_handed_to_the_creator(tmp_path: Path) -> None:
    code, output, _ = _run(tmp_path, "glue_fn_several")
    assert code == 0, output
    (request,) = _creator_requests(tmp_path)
    assert sorted(request["names"]) == sorted([_GLUE_OURS, "coa3devds_fedcba9876543210", "coa3devds_00112233445566aa"])


@pytest.mark.parametrize(
    ("scenario", "said"),
    [
        ("glue_fn_left", f"{_GLUE_OURS}: catalog, registration, connection still there"),
        ("glue_fn_left", "DeleteCatalog: InternalServiceException: try later"),
        ("glue_fn_refused", "refused: its connection is not in this deployment's connector security group"),
        ("glue_fn_silent", "the function's answer does not mention it"),
        ("glue_fn_native_left", "the query role still holds a Lake Formation grant on the Glue database sales"),
        ("glue_fn_invokefail", f"Could not invoke {_CREATOR}"),
        ("glue_fn_crash", "It answered: ValueError names must be a list"),
        ("glue_fn_unknown", f"Could not tell whether {_CREATOR} still exists"),
        ("glue_fn_listdeny", "Could not list the Glue connections"),
    ],
)
def test_what_the_creator_leaves_stops_the_run_before_any_stack_is_deleted(
    tmp_path: Path, scenario: str, said: str
) -> None:
    code, output, calls = _run(tmp_path, scenario)
    assert code == 1, output
    assert said in output
    assert "Stopping before any stack is deleted" in output
    assert "cdk destroy" not in calls
    assert "delete-stack" not in calls
    # The operator's own deletes would need a data lake administrator: not tried, not advised.
    assert "glue delete-catalog" not in calls and "lakeformation grant-permissions" not in calls
    assert "data lake administrator" not in output.split("Stopping before any stack is deleted")[1]
    assert "Upgrade the deployment" not in output


def test_a_function_older_than_the_teardown_call_stops_the_run_and_says_to_upgrade(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "glue_fn_old")
    assert code == 1, output
    assert "cdk destroy" not in calls and "delete-stack" not in calls
    assert "It answered: KeyError 'datasourceId'" in output
    assert "Upgrade the deployment to the version of this script" in output


def test_a_rerun_after_the_cause_is_gone_goes_on_to_delete_the_stacks(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "glue_fn_left")
    assert code == 1 and "cdk destroy" not in calls, output
    (tmp_path / "state" / "creator-fixed").touch()
    code, output, calls = _run(tmp_path, "glue_fn_left")
    assert code == 0, output
    assert calls.index(f"lambda invoke --function-name {_CREATOR}") < calls.index("cdk destroy")


def test_the_inspect_stack_is_not_deleted_when_the_creator_leaves_something(tmp_path: Path) -> None:
    # No stack at all: the stop comes before the integ suites' inspect stack too.
    code, output, calls = _run(tmp_path, "glue_fn_left")
    assert code == 1, output
    assert "describe-stacks --stack-name coa3-integ-aoss-inspect" not in calls


def test_a_catalog_the_operator_cannot_drop_keeps_its_connection_and_fails_the_run(tmp_path: Path) -> None:
    # Glue refuses DeleteConnection while the catalog exists: nothing else is tried, nor waited for.
    code, output, calls = _run(tmp_path, "glue_catalogdeny")
    assert code == 1, output
    assert "lakeformation grant-permissions" in calls  # tried, as an administrator could
    assert output.count(f"aws glue delete-catalog --region us-east-1 --catalog-id {_GLUE_OURS}") == 1
    assert (
        "aws lakeformation grant-permissions --region us-east-1 --permissions DROP --principal"
        f" DataLakePrincipalIdentifier=<your-principal-arn> --resource '{_GLUE_CATALOG}'"
    ) in output
    assert "only a data lake administrator grant DROP" in output
    assert "glue delete-connection" not in calls
    assert "deregister-resource" not in calls
    assert "Waiting up to" not in output
    assert "whose connection is gone" not in output  # its connection is still there


def test_catalogs_only_an_administrator_can_drop_stop_the_run_where_it_finds_them(tmp_path: Path) -> None:
    # The function whose role created them is gone and the operator is refused: the network stack
    # cannot go while their connections exist, so the run says so at step 5. A run that goes on
    # passes over fifteen deleted stacks and waits out two network stack deletes first: 44 minutes.
    code, output, calls = _run(tmp_path, "glue_catalogdeny")
    assert code == 1, output
    said = "The function whose role created these catalogs is gone."
    assert output.count(said) == 1
    assert 'See "destroy.sh 说联邦目录删不掉" in' in output
    assert "=== Step 6/7" not in output
    assert "cdk destroy" not in calls
    assert "delete-stack" not in calls
    assert "Stopping before any stack is deleted" in output.split(said)[1]


def test_a_rerun_after_an_admin_dropped_the_catalogs_deletes_the_connections(tmp_path: Path) -> None:
    code, output, _ = _run(tmp_path, "glue_catalogdeny")
    assert code == 1, output
    (tmp_path / "state" / "glue-catalog-dropped").touch()  # an administrator ran the printed commands
    code, output, calls = _run(tmp_path, "glue_catalogdeny")
    assert code == 0, output
    assert f"lakeformation deregister-resource --resource-arn {_GLUE_ARN}" in calls
    assert f"glue delete-connection --connection-name {_GLUE_OURS}" in calls
    assert "lakeformation grant-permissions" not in calls


def test_a_lake_formation_admin_grants_itself_drop_and_deletes_everything(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "glue_lfadmin")
    assert code == 0, output
    grant = (
        "lakeformation grant-permissions --region us-east-1 --principal"
        " DataLakePrincipalIdentifier=arn:aws:iam::123456789012:role/Admin"
        f" --resource {_GLUE_CATALOG} --permissions DROP"
    )
    delete = f"glue delete-connection --connection-name {_GLUE_OURS}"
    steps = [f"glue delete-catalog --catalog-id {_GLUE_OURS}", grant, delete]
    positions = [calls.find(step) for step in steps]
    assert -1 not in positions and positions == sorted(positions), calls
    assert calls.count(f"glue delete-catalog --catalog-id {_GLUE_OURS}") == 2
    assert "after granting arn:aws:iam::123456789012:role/Admin DROP on it" in output


def test_a_failed_delete_after_granting_drop_revokes_the_grant(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "glue_lfadmin_dropfails")
    assert code == 1, output
    grants, revokes = calls.count("lakeformation grant-permissions"), calls.count("lakeformation revoke-permissions")
    assert grants >= 1 and revokes == grants, calls
    assert calls.index("lakeformation grant-permissions") < calls.index("lakeformation revoke-permissions")
    assert f"aws glue delete-catalog --region us-east-1 --catalog-id {_GLUE_OURS}" in output


def test_a_revoke_that_fails_after_a_failed_delete_reports_the_grant_left(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "glue_lfadmin_revokefail")
    assert code == 1, output
    assert "so the grant is still on it" in output
    revoke = (
        "aws lakeformation revoke-permissions --region us-east-1 --permissions DROP --principal"
        f" DataLakePrincipalIdentifier=arn:aws:iam::123456789012:role/Admin --resource '{_GLUE_CATALOG}'"
    )
    assert f"ERROR:   {revoke}" in output


def test_a_catalog_gone_by_the_retry_after_the_grant_counts_as_dropped(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "glue_lfadmin_retrynotfound")
    assert code == 0, output
    assert calls.count(f"glue delete-catalog --catalog-id {_GLUE_OURS}") == 2
    assert f"glue delete-connection --connection-name {_GLUE_OURS}" in calls
    assert "lakeformation revoke-permissions" not in calls  # the grant went with the catalog


def test_a_failure_step_8_clears_does_not_fail_the_run(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "glue_listonce")
    assert code == 0, output
    assert "Could not list the Glue connections" in output  # step 5, throttled
    assert "could not delete or look up" not in output
    assert calls.count(f"glue delete-connection --connection-name {_GLUE_OURS}") == 1


def test_a_catalog_whose_connection_is_gone_is_reported_not_a_failure(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "glue_orphancatalog")
    assert code == 0, output
    assert "Federated catalogs left whose connection is gone" in output
    # Matched by name alone: it may be an alias's, so the commands come with a warning.
    assert "they may belong to another" in output
    assert "deployment whose prefix and env sanitise to the same name: check that before running" in output
    assert f"aws glue delete-catalog --region us-east-1 --catalog-id {_GLUE_OURS}" in output


@pytest.mark.parametrize(
    ("scenario", "command"),
    [
        ("glue_deregdeny", f"aws lakeformation deregister-resource --region us-east-1 --resource-arn {_GLUE_ARN}"),
        ("glue_deletedeny", f"aws glue delete-connection --region us-east-1 --connection-name {_GLUE_OURS}"),
        ("glue_listdeny", "aws glue get-connections --region us-east-1"),  # not taken as "none"
    ],
)
def test_federated_glue_left_behind_fails_the_run_with_the_command(tmp_path: Path, scenario: str, command: str) -> None:
    code, output, calls = _run(tmp_path, scenario)
    assert code == 1, output
    assert command in output
    assert "No federated Glue connections" not in output
    if scenario == "glue_deregdeny":  # the connection still goes, so the network stack can
        assert calls.count(f"glue delete-connection --connection-name {_GLUE_OURS}") == 1
        assert calls.count("lakeformation deregister-resource") == 1


def test_a_registration_whose_connection_is_gone_is_deregistered(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "glue_dangling")
    assert code == 0, output
    assert f"Deregistered {_GLUE_ARN} from Lake Formation" in output


def test_a_connection_still_being_created_is_deleted_once_ready(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "glue_inprogress")
    assert code == 0, output
    assert "is still being created" in output
    assert calls.count("glue get-connection --name") == 3
    assert calls.rindex("glue get-connection --name") < calls.index("glue delete-connection")


def test_glue_enis_still_held_after_the_wait_fail_the_run(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "glue_held")
    assert code == 1, output
    assert "Glue is still releasing the ENIs of deleted federated connections on sg-connector: eni-glue1" in output
    assert "Teardown deferred" not in output
    assert "unbound variable" not in output
    assert "delete-network-interface" not in calls  # attached: AWS's to release
    assert "delete-stack --stack-name coa3-dev-network" in calls  # its NAT gateway and endpoints still go


def test_a_network_stack_without_a_connector_group_is_not_a_glue_failure(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "glue_nosg")
    assert code == 0, output
    assert "No federated Glue connections of this deployment" in output
    assert "Values=sg-connector" not in calls


def test_a_failed_glue_eni_lookup_fails_the_run_without_waiting(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "glue_enilookupfail")
    assert code == 1, output
    assert "Could not tell whether Glue still holds ENIs of federated connections on sg-connector" in output
    assert "unknown (the lookup failed: An error occurred (UnauthorizedOperation))" in output
    assert "Waiting up to" not in output
    assert calls.count("Values=sg-connector") == 1  # not polled for 30 minutes


def test_an_aliased_connection_on_the_connector_group_is_not_waited_for(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "glue_rolealias_sg")
    assert code == 1, output
    assert "Leaving Glue connection coa3devds_aaaaaaaaaaaaaaaa: named like this deployment's" in output
    assert "It uses the connector security group sg-connector: coa3-dev-network cannot be deleted" in output
    assert "Waiting up to" not in output
    assert "glue delete-connection" not in calls


def test_no_glue_eni_is_deleted_while_a_connection_still_uses_the_group(tmp_path: Path) -> None:
    _, output, calls = _run(tmp_path, "glue_foreign_available_eni")
    assert "Glue connection demo-pg is not this deployment's but uses its connector security group" in output
    assert "delete-network-interface" not in calls  # the available ENI may be demo-pg's
    assert "Waiting up to" not in output


def test_an_orphaned_glue_eni_is_deleted_and_an_attached_one_awaited(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "glue_orphan")
    assert code == 0, output
    assert "Glue released them" in output
    deleted = re.findall(r"delete-network-interface --network-interface-id (\S+)", calls)
    assert deleted == ["eni-glue-orphan"]  # neither the attached one nor one that is not Glue's
    assert calls.index("eni-glue-orphan") < calls.index("delete-stack --stack-name coa3-dev-network")


def test_agentcore_alone_holding_after_the_glue_sweep_still_defers(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "glue_agentcore")
    assert code == 3, output
    assert "Teardown deferred" in output
    assert f"glue delete-connection --connection-name {_GLUE_OURS}" in calls


def test_a_lambda_eni_holding_a_network_group_is_swept_and_the_stack_deleted_again(tmp_path: Path) -> None:
    # AgentCore holds the runtime groups too: still a deferral, once the Lambda ENI is gone.
    code, output, calls = _run(tmp_path, "lambdapinned")
    assert code == 3, output
    assert "delete-network-interface --network-interface-id eni-lambda1" in calls
    assert calls.count("delete-stack --stack-name coa3-dev-network") == 2


def test_a_group_whose_stack_is_still_there_is_left_to_it(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "ownerlive")
    assert code == 1, output  # the verification reports the live stack
    assert "delete-security-group --group-id sg-mcp" not in calls
    assert "delete-security-group --group-id sg-serve" in calls


def test_already_deleted_security_group_is_not_pending(tmp_path: Path) -> None:
    code, output, _ = _run(tmp_path, "sgnotfound")
    assert code == 0, output


# An imported VPC needs its execute-api endpoint: synth fails without it.
_IMPORTED_VPC = {"SCL_VPC_ID": "vpc-imported", "SCL_EXECUTE_API_VPC_ENDPOINT_ID": "vpce-0abc123def4567890"}


def test_imported_vpc_deletes_the_network_stack_and_waits_only_for_the_groups(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "imported", **_IMPORTED_VPC)
    assert code == 3, output
    assert "delete-stack --stack-name coa3-dev-network" in calls
    assert "aws ec2 delete-security-group --region us-east-1 --group-id sg-mcp" in output


def test_imported_vpc_rerun_command_keeps_the_vpc_id(tmp_path: Path) -> None:
    code, output, _ = _run(tmp_path, "imported", **_IMPORTED_VPC)
    assert code == 3, output
    assert "SCL_PREFIX=coa3 AWS_REGION=us-east-1 SCL_VPC_ID=vpc-imported ./scripts/destroy.sh dev" in output


def test_imported_vpc_waits_for_the_enis_too(tmp_path: Path) -> None:
    code, output, _ = _run(tmp_path, "imported", **_IMPORTED_VPC, SCL_ENI_WAIT_MAX_SECONDS="1")
    assert code == 3, output
    assert "Waiting up to 1s" in output


def test_region_split_is_refused(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "clean", AWS_DEFAULT_REGION="eu-west-1")
    assert code == 1, output
    assert "set them to the same region" in output
    assert "delete-agent-runtime" not in calls


def test_the_aoss_inspect_stack_is_deleted_before_the_network_stack(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "inspect")
    assert code == 0, output
    delete_inspect = "delete-stack --stack-name coa3-integ-aoss-inspect"
    assert calls.index(delete_inspect) < calls.index("delete-stack --stack-name coa3-dev-network")
    # Awaited in step 7, and its detached Lambda ENIs are swept like the deployment's own.
    assert calls.rindex("describe-stacks --stack-name coa3-integ-aoss-inspect") > calls.index(delete_inspect)
    assert "AWS Lambda VPC ENI-coa3-integ-aoss-inspect*" in calls


def test_a_deployment_without_the_inspect_stack_never_mentions_it(tmp_path: Path) -> None:
    # The inspect stack is internal test infrastructure; customers never have it.
    code, output, _ = _run(tmp_path, "clean")
    assert code == 0, output
    assert "aoss-inspect" not in output


def test_an_aoss_inspect_stack_that_will_not_delete_fails_the_teardown(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "inspectfail")
    assert code == 1, output
    assert calls.count("delete-stack --stack-name coa3-integ-aoss-inspect") == 2  # again after the ENI sweep
    assert "coa3-integ-aoss-inspect\tDELETE_FAILED" in output


def test_a_failed_inspect_stack_lookup_does_not_mark_a_customer_run_unverified(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "inspectunknown")
    assert code == 0, output
    assert "Could not check for the integ test inspect stack" in output
    assert "delete-stack --stack-name coa3-integ-aoss-inspect" not in calls


def test_an_inspect_stack_hidden_by_a_failed_lookup_is_still_reported(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "inspectflaky")
    assert code == 1, output
    assert "coa3-integ-aoss-inspect\tCREATE_COMPLETE" in output
    assert "delete-stack --stack-name coa3-integ-aoss-inspect" not in calls


def test_the_vkg_drain_wait_describes_more_than_ten_services_in_batches(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "vkg_many")
    assert code == 0, output
    describes = [line for line in calls.splitlines() if "ecs describe-services" in line]
    assert len(describes) == 2  # 11 services: one call of 10, one of 1
    assert all(line.count("service/coa3-dev-vkg-cluster/") <= 10 for line in describes)
    assert "All VKG services INACTIVE." in output
    assert "describe-services failed" not in output


def test_a_cli_warning_on_a_successful_describe_is_not_a_failure(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "vkg_warning")
    assert code == 0, output
    assert calls.count("ecs describe-services") == 1
    assert "All VKG services INACTIVE." in output
    assert "describe-services failed" not in output


def test_a_failed_describe_is_reported_with_its_error_on_one_line(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "vkg_throttled")
    assert code == 0, output
    assert calls.count("ecs describe-services") == 2  # retried after the failure
    assert (
        "WARN:  describe-services failed: An error occurred (ThrottlingException) when calling the"
        " DescribeServices operation: Rate exceeded\n"
    ) in output
    assert "All VKG services INACTIVE." in output


def test_a_describe_that_returns_no_count_is_not_reported_as_a_failed_call(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "vkg_none")
    assert code == 0, output
    assert calls.count("ecs describe-services") == 2
    assert "describe-services returned unexpected output instead of a count: 'None'" in output
    assert "describe-services failed" not in output
    assert "All VKG services INACTIVE." in output


def test_the_vkg_drain_wait_sums_the_batches_until_every_service_is_inactive(tmp_path: Path) -> None:
    # 23 services in batches of 10, 10 and 3. Still active per poll: 7+10+3, 3+10+0, 0+10+0, then 0.
    # The middle batch drains last, so counting only the first batch would stop after the third
    # poll, and counting only the last one after the second.
    code, output, calls = _run(tmp_path, "vkg_drain")
    assert code == 0, output
    describes = [line for line in calls.splitlines() if "ecs describe-services" in line]
    assert len(describes) == 12  # 4 polls of 3 batches
    assert [line.count("service/coa3-dev-vkg-cluster/") for line in describes] == [10, 10, 3] * 4
    for k in range(1, 24):  # every service in exactly one batch per poll
        assert sum(bool(re.search(rf"/coa3-dev-vkg-ns{k} ", line)) for line in describes) == 4, k
    assert "All VKG services INACTIVE." in output
    assert "still not INACTIVE" not in output


def test_a_vkg_cluster_gone_during_the_drain_wait_counts_as_no_services_left(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "vkg_clustergone")
    assert code == 0, output
    assert calls.count("ecs describe-services") == 1  # no retries for the whole wait budget
    assert "VKG cluster 'coa3-dev-vkg-cluster' no longer exists, so no services remain" in output
    assert "ClusterNotFoundException" in output
    assert "describe-services failed" not in output


@pytest.mark.parametrize(
    ("scenario", "warning"),
    [
        ("vkg_batchfail", "describe-services failed: An error occurred (ThrottlingException)"),
        ("vkg_batchnone", "describe-services returned unexpected output instead of a count: 'None'"),
    ],
)
def test_a_later_batch_failing_discards_the_poll_instead_of_using_the_partial_count(
    tmp_path: Path, scenario: str, warning: str
) -> None:
    # 11 services: batch 1 is drained from the start, batch 2 fails on the first poll,
    # has 1 left on the second and none on the third. Batch 1's 0 alone must not end the wait.
    code, output, calls = _run(tmp_path, scenario)
    assert code == 0, output
    describes = [line for line in calls.splitlines() if "ecs describe-services" in line]
    assert [line.count("service/coa3-dev-vkg-cluster/") for line in describes] == [10, 1] * 3
    assert output.count(warning) == 1
    assert "Treating the services as still active and retrying" in output
    assert "All VKG services INACTIVE." in output  # only after the third, complete poll


def test_describe_failures_through_the_whole_wait_budget_go_on_to_cdk_destroy(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "vkg_alwaysthrottled", SCL_ECS_WAIT_MAX_SECONDS="0")
    assert code == 0, output
    assert calls.count("ecs describe-services") == 1  # the budget ends the retries
    assert "Could not count the VKG services through the 0s" in output
    assert "All VKG services INACTIVE." not in output
    assert "cdk destroy" in calls


def test_an_error_that_only_mentions_cluster_not_found_is_retried(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "vkg_clustermention")
    assert code == 0, output
    assert calls.count("ecs describe-services") == 2
    assert "describe-services failed: An error occurred (AccessDeniedException)" in output
    assert "no longer exists" not in output
    assert "All VKG services INACTIVE." in output


def test_the_namespaces_task_definitions_are_deregistered_once_each(tmp_path: Path) -> None:
    """The families are found by their prefix, each family's revisions by its whole name.

    ListTaskDefinitions takes a family name, not a prefix: asked for "<prefix>-<env>-vkg-" it
    answers nothing, and a real teardown ended with "Deregistered 0" and the families ACTIVE.
    """
    code, output, calls = _run(tmp_path, "vkg_taskdefs")
    assert code == 0, output
    deregistered = re.findall(r"deregister-task-definition --task-definition \S+/(\S+)", calls)
    # Not the template family (CloudFormation's), not a sibling deployment's, not a name that only begins alike.
    assert sorted(deregistered) == sorted(["coa3-dev-vkg-ns1:1", "coa3-dev-vkg-ns1:2", "coa3-dev-vkg-ns10:1"])
    assert "Deregistered 3 VKG task definition(s)." in output
    assert "ecs list-task-definition-families --family-prefix coa3-dev-vkg- --status ACTIVE" in calls
    assert "ecs list-task-definitions --family-prefix coa3-dev-vkg- " not in calls
    # A second run finds nothing left to deregister.
    code, output, calls = _run(tmp_path, "vkg_taskdefs")
    assert code == 0, output
    assert "Deregistered 0 VKG task definition(s)." in output
    assert "ecs deregister-task-definition" not in calls


def test_a_failed_listing_ends_with_the_warning_not_the_success_line(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "vkg_taskdefsdenied")
    assert code == 0, output  # leftover revisions don't block the teardown
    assert "Could not list the VKG task-definition families" in output
    assert "1 VKG task-definition listing(s) or deregistration(s) failed" in output
    assert "Deregistered 0 VKG task definition(s)" not in output
    assert "ecs deregister-task-definition" not in calls


def test_one_family_that_cannot_be_listed_does_not_keep_the_others(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "vkg_taskdefsonedenied")
    assert code == 0, output
    assert "Could not list the task definitions of coa3-dev-vkg-ns10" in output
    assert "1 VKG task-definition listing(s) or deregistration(s) failed" in output
    deregistered = re.findall(r"deregister-task-definition --task-definition \S+/(\S+)", calls)
    assert sorted(deregistered) == ["coa3-dev-vkg-ns1:1", "coa3-dev-vkg-ns1:2"]


# ── what the running services made per namespace and per source, outside every stack ──

_NS_A, _NS_B, _NS_C = (
    "2cab13e2-8a0c-4ee4-ae99-0a1b2c3d4e5f",
    "7d0e9f1a-3b5c-4d6e-8f70-112233445566",
    "c4d5e6f7-0819-4a2b-9c3d-a1b2c3d4e5f6",
)
# "<name>|<managed tag>|<namespace tag>|<full or empty>", two to a page of the listing.
_WORKGROUPS = " ".join(
    [
        "primary|||full",
        f"coa3-dev-{_NS_A}|true|{_NS_A}|full",
        "coa3-dev-sources-discovery|||full",  # the sources stack's own
        f"coa3-dev-b-{_NS_A}|true|{_NS_A}|full",  # a sibling deployment's: same tags, another name
        f"coa3-dev-{_NS_B}|true|{_NS_B}|empty",
        f"coa3-dev-{_NS_C}||{_NS_C}|full",  # named like ours, not tagged managed
        f"coa3-dev-b-{_NS_B}|true|b-{_NS_B}|full",  # name and tag agree, but no namespace id looks like that
        f"coa3-dev-{_NS_C}x|true|{_NS_A}|full",  # the tag names another namespace
        f"other-dev-{_NS_A}|true|{_NS_A}|full",
        f"coa3-dev-{_NS_C[:-1]}0|true|{_NS_C[:-1]}0|full",  # on the last page
    ]
)
_OUR_WORKGROUPS = sorted([f"coa3-dev-{_NS_A}", f"coa3-dev-{_NS_B}", f"coa3-dev-{_NS_C[:-1]}0"])


def _deleted_workgroups(calls: str) -> list[str]:
    return sorted(re.findall(r"athena delete-work-group .*--work-group (\S+)", calls))


def test_each_namespaces_athena_workgroup_is_deleted_with_its_query_history(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "clean", FAKE_WORKGROUPS=_WORKGROUPS)
    assert code == 0, output
    assert _deleted_workgroups(calls) == _OUR_WORKGROUPS
    assert "Deleted 3 Athena workgroup(s) of this deployment's namespaces." in output
    assert "Could not delete the Athena workgroup" not in output
    # Athena refuses to delete a workgroup with query history unless told to delete that too.
    deletes = [line for line in calls.splitlines() if "athena delete-work-group" in line]
    assert deletes and all("--recursive-delete-option" in line for line in deletes)
    # Every page of the listing was read, and a workgroup was judged by its own tags.
    assert calls.count("athena list-work-groups") == 5
    assert f"--resource-arn arn:aws:athena:us-east-1:123456789012:workgroup/coa3-dev-{_NS_A} " in calls
    # Before the stacks: nothing else of the teardown waits for it.
    assert calls.index("athena delete-work-group") < calls.index("cdk destroy")
    # Nothing is left for a second run.
    code, output, calls = _run(tmp_path, "clean", FAKE_WORKGROUPS=_WORKGROUPS)
    assert code == 0, output
    assert _deleted_workgroups(calls) == []
    assert "Deleted 0 Athena workgroup(s)" in output


@pytest.mark.parametrize(
    ("denied", "said"),
    [
        ("list", "Could not list the Athena workgroups"),
        (f"tags:coa3-dev-{_NS_A}", f"Could not read the tags of the Athena workgroup coa3-dev-{_NS_A}, so it is left"),
        (
            "delete",
            f"aws athena delete-work-group --region us-east-1 --work-group coa3-dev-{_NS_A} --recursive-delete-option",
        ),
    ],
)
def test_a_workgroup_that_cannot_be_read_or_deleted_is_said_and_does_not_stop_the_teardown(
    tmp_path: Path, denied: str, said: str
) -> None:
    code, output, calls = _run(tmp_path, "clean", FAKE_WORKGROUPS=_WORKGROUPS, FAKE_ATHENA_DENIED=denied)
    assert code == 0, output
    assert said in output
    assert "Deleted 3 Athena workgroup(s)" not in output
    assert "cdk destroy" in calls
    if denied.startswith("tags:"):  # the others are still deleted; the unread one is never deleted blind
        assert _deleted_workgroups(calls) == _OUR_WORKGROUPS[1:]
        assert "1 Athena workgroup(s) of this deployment's namespaces could not be read or deleted" in output


_RULES = "coa3-dev-glue-rescan-src-1 coa3-dev-glue-rescan-src-2 coa3-dev-b-glue-rescan-src-1 other-glue-rescan-src-1"


def test_each_sources_glue_event_rule_is_deleted_after_its_target(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "clean", FAKE_RULES=_RULES)
    assert code == 0, output
    assert "events list-rules --region us-east-1 --name-prefix coa3-dev-glue-rescan-" in calls
    deleted = sorted(re.findall(r"events delete-rule .*--name (\S+)", calls))
    assert deleted == ["coa3-dev-glue-rescan-src-1", "coa3-dev-glue-rescan-src-2"]
    for rule in deleted:  # EventBridge refuses to delete a rule that still has a target
        assert calls.index(f"events remove-targets --region us-east-1 --rule {rule} ") < calls.index(
            f"events delete-rule --region us-east-1 --name {rule}"
        )
    assert "Deleted 2 Glue-event rule(s) of this deployment's sources." in output
    code, output, calls = _run(tmp_path, "clean", FAKE_RULES=_RULES)
    assert code == 0, output
    assert "events delete-rule" not in calls and "Deleted 0 Glue-event rule(s)" in output


@pytest.mark.parametrize(
    ("denied", "said"),
    [
        ("list", "Could not list the Glue-event rules under coa3-dev-glue-rescan-"),
        ("delete", "Could not delete the rule coa3-dev-glue-rescan-src-1"),
    ],
)
def test_a_rule_that_cannot_be_deleted_is_said_and_does_not_stop_the_teardown(
    tmp_path: Path, denied: str, said: str
) -> None:
    code, output, calls = _run(tmp_path, "clean", FAKE_RULES=_RULES, FAKE_EVENTS_DENIED=denied)
    assert code == 0, output
    assert said in output
    assert "Deleted 2 Glue-event rule(s)" not in output
    assert "cdk destroy" in calls


def test_a_rerun_after_every_stack_is_gone_removes_what_the_namespaces_left(tmp_path: Path) -> None:
    """The first teardown deleted every stack and left a workgroup, a rule and a task-definition family."""
    code, output, _ = _run(tmp_path, "vkg_taskdefs", FAKE_ATHENA_DENIED="list", FAKE_EVENTS_DENIED="list")
    assert code == 0, output
    (tmp_path / "state" / "td-deregistered").unlink()  # that teardown deregistered none: all still ACTIVE
    code, output, calls = _run(tmp_path, "vkg_taskdefs", FAKE_WORKGROUPS=_WORKGROUPS, FAKE_RULES=_RULES)
    assert code == 0, output
    assert "Deregistered 3 VKG task definition(s)." in output
    assert _deleted_workgroups(calls) == _OUR_WORKGROUPS
    assert "Deleted 2 Glue-event rule(s) of this deployment's sources." in output


# ── a deployment that keeps its data (data_retention=retain) ────────────────


def test_a_deployment_that_keeps_nothing_is_told_nothing_about_kept_data(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "clean")
    assert code == 0, output
    assert "keeps its data" not in output
    assert "Kept: " not in output.replace("Kept: the entry", "")
    assert not (tmp_path / "retained").exists()
    # Every stack of the app was asked what it keeps, before the first delete.
    asked = [i for i, line in enumerate(calls.splitlines()) if "cloudformation get-template" in line]
    deleted = [i for i, line in enumerate(calls.splitlines()) if " delete-" in line or "cdk destroy" in line]
    assert asked and deleted and max(asked) < min(deleted)


def test_kept_data_is_announced_before_anything_is_deleted_and_listed_at_the_end(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "clean", FAKE_KEEPS_DATA="1")
    assert code == 0, output

    # Before step 1: what will stay, where it is recorded, and how to remove the data too.
    before = output[: output.index("=== Step 1/7")]
    assert (
        "This deployment keeps its data: 1 bucket, 1 graph database cluster stay when their stacks are deleted."
        in before
    )
    assert "SCL_DATA_RETENTION=ephemeral" in before
    ledger = tmp_path / "retained" / f"{PREFIX}-dev.us-east-1.tsv"
    assert str(ledger) in before
    assert "coa3-dev-neptune" in ledger.read_text()

    # At the end: what was kept, by name, and what can be done with it.
    after = output[output.index("All coa3-dev stacks deleted.") :]
    assert "Kept: 2 resource(s) that hold data, on purpose (a retain policy in their stack)" in after
    assert "coa3-dev-neptune" in after and "coa3-dev-athena-results" in after
    assert "(was in coa3-dev-storage)" in after
    assert "A redeployment of coa3-dev from this host is refused while they are recorded there" in after
    assert "kept_resources.py forget --prefix coa3 --env dev --region us-east-1" in after
    # The record marks them as kept, which is what a later deploy from this host reads.
    assert [line.split("\t")[-1] for line in ledger.read_text().splitlines()[1:]] == ["yes", "yes", "yes"]
    assert (
        "aws neptune modify-db-cluster --region us-east-1 --db-cluster-identifier NAME --no-deletion-protection"
        in after
    )
    # What is not data is counted, not listed.
    assert "sg-kept" not in after

    # The script itself deleted none of them: it only looked whether they are still there.
    for line in calls.splitlines():
        if "coa3-dev-neptune" in line or "coa3-dev-athena-results" in line:
            assert "neptune describe-db-clusters" in line or "s3api head-bucket" in line, line


def test_a_rerun_after_the_kept_data_was_deleted_lists_only_what_is_still_there(tmp_path: Path) -> None:
    """The operator deleted what was kept with the printed commands, then ran the script again."""
    code, output, _ = _run(tmp_path, "clean", FAKE_KEEPS_DATA="1")
    assert code == 0 and "Kept: 2 resource(s)" in output, output
    ledger = tmp_path / "retained" / f"{PREFIX}-dev.us-east-1.tsv"

    code, output, _ = _run(tmp_path, "clean", FAKE_KEEPS_DATA="1", FAKE_KEPT_DELETED="1")

    assert code == 0, output
    assert "Kept: " not in output.replace("Kept: the entry", "")
    assert "Not there any more, so no longer recorded as kept" in output
    assert "coa3-dev-neptune" not in ledger.read_text() and "coa3-dev-athena-results" not in ledger.read_text()


def test_kept_data_is_listed_when_the_teardown_fails_too(tmp_path: Path) -> None:
    """A run that ends with a stack left still says what the stacks that are gone kept."""
    code, output, _ = _run(tmp_path, "unknown", FAKE_KEEPS_DATA="1")
    assert code == 1, output
    assert "Kept: 2 resource(s) that hold data, on purpose (a retain policy in their stack)" in output
    assert "coa3-dev-neptune" in output


# What a refused or stopped run must not have done: any delete, and any change of the protection.
_MUTATIONS = ("delete", "cdk destroy", "update-termination-protection", "s3 rm")


def test_stacks_protected_against_deletion_stop_the_run_before_anything_is_deleted(tmp_path: Path) -> None:
    """A deployment that keeps its data is deployed with termination protection on its data stacks."""
    code, output, calls = _run(
        tmp_path, "clean", FAKE_KEEPS_DATA="1", FAKE_PROTECTED_STACKS="coa3-dev-storage coa3-dev-mcp"
    )
    assert code == 2, output
    assert "=== Step 1/7" not in output
    assert "2 stack(s) of coa3-dev have termination protection on" in output
    assert "Nothing was deleted, and this script does not turn the protection off." in output
    # What is kept was still announced and recorded first: reads only.
    assert output.index("This deployment keeps its data") < output.index("termination protection on")

    # The two ways on: with the data (redeploy as ephemeral), or without it (the operator's own commands).
    assert "SCL_DATA_RETENTION=ephemeral" in output[output.index("termination protection on") :]
    for stack in ("coa3-dev-storage", "coa3-dev-mcp"):
        assert (
            "aws cloudformation update-termination-protection --region us-east-1 "
            f"--no-enable-termination-protection --stack-name {stack}"
        ) in output
    assert "--stack-name coa3-dev-network" not in output[output.index("turn the protection off yourself") :]

    # It looked at every stack of the app, and changed nothing.
    for stack in ("coa3-dev-network", "coa3-dev-mcp", "coa3-dev-storage"):
        assert (
            f"describe-stacks --stack-name {stack} --region us-east-1 --query Stacks[0].EnableTerminationProtection"
            in calls
        )
    assert not [line for line in calls.splitlines() if any(word in line for word in _MUTATIONS)], calls


def test_the_teardown_runs_once_the_operator_has_turned_the_protection_off(tmp_path: Path) -> None:
    code, output, _ = _run(tmp_path, "clean", FAKE_PROTECTED_STACKS="coa3-dev-storage")
    assert code == 2, output
    # The operator ran the printed command; the same state directory makes this a re-run.
    code, output, calls = _run(tmp_path, "clean")
    assert code == 0, output
    assert "termination protection on" not in output
    assert "EnableTerminationProtection" in calls and "cdk destroy" in calls
    assert "update-termination-protection" not in calls  # never by this script


def test_an_unreadable_termination_protection_stops_the_run_before_anything_is_deleted(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "protectdeny")
    assert code == 1, output
    assert "Could not read whether these stacks are protected against deletion" in output
    assert "coa3-dev-storage: " in output and "Nothing was deleted." in output
    assert "=== Step 1/7" not in output
    assert not [line for line in calls.splitlines() if any(word in line for word in _MUTATIONS)], calls


# ── Protected tables, and what no stack owns ──────────────────────────────────────────


def test_a_table_its_stack_deletes_is_unprotected_before_anything_is_deleted(tmp_path: Path) -> None:
    """An ephemeral redeploy leaves the tables protected, and their stacks would end in DELETE_FAILED on them."""
    code, output, calls = _run(tmp_path, "clean", FAKE_PROTECTED_TABLE="on")
    assert code == 0, output
    assert "table coa3-dev-roles (coa3-dev-authnz): deletion protection turned off" in output
    lines = calls.splitlines()
    unprotect = next(i for i, line in enumerate(lines) if "--no-deletion-protection-enabled" in line)
    first_delete = next(i for i, line in enumerate(lines) if " delete-" in line or "cdk destroy" in line)
    assert unprotect < first_delete


def test_a_table_that_cannot_be_unprotected_stops_the_run_with_nothing_deleted(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "clean", FAKE_PROTECTED_TABLE="denied")
    assert code == 1
    assert "deletion protection could not be turned off" in output
    assert "Nothing was deleted" in output
    assert " delete-" not in calls and "cdk destroy" not in calls


def test_a_deployment_that_keeps_its_data_is_not_unprotected(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "clean", FAKE_KEEPS_DATA="1")
    assert "graph database cluster coa3-dev-neptune (coa3-dev-storage) is kept when its stack is deleted" in output
    assert "--no-deletion-protection" not in calls


def test_what_no_stack_owns_is_named_at_the_end_and_a_siblings_is_not(tmp_path: Path) -> None:
    """A teardown leaves log groups and parameters that no stack lists."""
    code, output, calls = _run(tmp_path, "sibling", FAKE_LEFTOVERS="1")
    assert code == 0, output
    assert "Left: 2 log group(s) and 2 SSM parameter(s) under this deployment's names that no stack owns." in output
    for name in (
        "log group  /aws/lambda/coa3-dev-vkg-reload",
        "log group  /aws/bedrock-agentcore/runtimes/coa3_dev_mcp_svc_launchpad-AbCdEf1234-DEFAULT",
        "parameter  /coa3/dev/deploy/inputs/SCL_PREFIX",
        "parameter  /coa3/dev/deploy/record/release",
    ):
        assert name in output
    assert "coa3-dev-b-vkg-reload" not in output  # the sibling deployment coa3-dev-b's
    assert "SCL_DESTROY_DELETE_LEFTOVERS=true" in output
    assert "logs delete-log-group" not in calls and "ssm delete-parameter " not in calls


def test_what_no_stack_owns_is_deleted_when_asked(tmp_path: Path) -> None:
    code, output, calls = _run(tmp_path, "sibling", FAKE_LEFTOVERS="1", SCL_DESTROY_DELETE_LEFTOVERS="true")
    assert code == 0, output
    deleted = [
        line for line in calls.splitlines() if "logs delete-log-group" in line or "ssm delete-parameter " in line
    ]
    assert len(deleted) == 4 and not [line for line in deleted if "coa3-dev-b-" in line]
    assert "Deleted log group /aws/lambda/coa3-dev-vkg-reload" in output
    assert "Deleted SSM parameter /coa3/dev/deploy/record/release" in output


def test_a_teardown_without_such_leftovers_says_nothing_about_them(tmp_path: Path) -> None:
    code, output, _ = _run(tmp_path, "clean")
    assert code == 0, output
    assert "Left:" not in output and "Could not look for" not in output


# ── A security group the script kept out of a stack's delete ─────────────────
# Seen on a fresh environment's uninstall (1.0.10 candidate): AgentCore had not released four
# ENIs when the identity stack was deleted, and they held its JwksClientSG too, which the
# runtimes use beside their own groups. The script kept that group out of the delete, and from
# then on no run knew of it: the runtime groups are found by name, and it is not one of them.
# Here the mcp stack stands in for the identity stack, sg-jwks for JwksClientSG.


def _ledger(tmp_path: Path) -> str:
    path = tmp_path / "retained" / "coa3-dev.us-east-1.tsv"
    return path.read_text() if path.exists() else ""


def _commands_for(output: str, sg: str) -> int:
    return output.count(f"aws ec2 delete-security-group --region us-east-1 --group-id {sg}")


def test_a_group_kept_out_of_a_delete_is_recorded_and_answered_for_on_every_run(tmp_path: Path) -> None:
    # First run: the group fails its stack's delete on AgentCore's ENIs and is kept out of it.
    code, output, calls = _run(tmp_path, "jwks")
    assert code == 3, output
    assert "--retain-resources JwksClientSGF05C680C" in calls
    assert "sg-jwks" in _ledger(tmp_path) and "JwksClientSGF05C680C" in _ledger(tmp_path)
    # Two runtimes name it: it is listed once, with its command.
    assert _commands_for(output, "sg-jwks") == 1, output

    # Later runs: the runtimes are gone, so nothing names it but the record.
    (tmp_path / "state" / "runtimes-gone").touch()
    code, output, calls = _run(tmp_path, "jwks")
    assert code == 3, output
    assert _commands_for(output, "sg-jwks") == 1, output
    assert "delete-security-group --group-id sg-jwks" not in calls  # AgentCore still holds it

    # Once AgentCore lets go, the next run deletes it, and the record drops it.
    (tmp_path / "state" / "enis-released").touch()
    code, output, calls = _run(tmp_path, "jwks")
    assert code == 0, output
    assert "delete-security-group --group-id sg-jwks" in calls
    assert "sg-jwks" not in _ledger(tmp_path)


def test_a_group_an_older_run_kept_unrecorded_is_found_by_its_stack_in_this_vpc(tmp_path: Path) -> None:
    """The state the old script left: the group in no stack, not in the record, the network stack gone."""
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "network-gone").touch()
    # Another stack's group in this VPC, and a group of this app's stack in another VPC.
    tagged = "sg-theirs:vpc-123:lpcoa-dev-vpc sg-network-own:vpc-other:coa3-dev-mcp"
    code, output, calls = _run(tmp_path, "jwksorphan", SCL_VPC_ID="vpc-123", FAKE_TAGGED_SGS=tagged)
    assert code == 3, output
    assert _commands_for(output, "sg-jwks") == 1, output
    # Looked for in this VPC, among groups that CloudFormation made for this app's stacks only.
    search = (tmp_path / "state" / "tag-searches").read_text()
    assert "Name=vpc-id,Values=vpc-123" in search
    assert "Values=coa3-dev-network,coa3-dev-mcp,coa3-dev-storage" in search

    (tmp_path / "state" / "enis-released").touch()
    code, output, calls = _run(tmp_path, "jwksorphan", SCL_VPC_ID="vpc-123", FAKE_TAGGED_SGS=tagged)
    assert code == 0, output
    assert "delete-security-group --group-id sg-jwks" in calls
    # Neither of the others is touched or named.
    assert not (tmp_path / "state" / "wrong-deletes").exists()
    assert "sg-theirs" not in output and "sg-network-own" not in output


def test_a_group_found_by_its_stack_where_the_vpc_is_not_known_is_named_not_deleted(tmp_path: Path) -> None:
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "network-gone").touch()
    (tmp_path / "state" / "enis-released").touch()
    code, output, calls = _run(tmp_path, "jwksorphan_novpc")
    assert code == 1, output
    assert "delete-security-group --group-id sg-jwks" not in calls
    assert "sg-jwks" in output and "SCL_VPC_ID" in output
    assert _commands_for(output, "sg-jwks") == 1, output
