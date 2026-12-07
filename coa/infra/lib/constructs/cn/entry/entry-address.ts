// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

import * as cdk from "aws-cdk-lib";
import { Construct } from "constructs";
import { SCLConstruct } from "../../scl-construct";
import { ENTRY_DEFAULT_PORT, entryOrigin } from "./entry-contract";

/** Shape of an Elastic IP allocation id. */
const ALLOCATION_ID = /^eipalloc-[0-9a-f]{8,17}$/;

/** True for a dotted-quad IPv4 address without leading zeros. */
export function isIpv4Address(value: string): boolean {
  const octets = value.split(".");
  return (
    octets.length === 4 &&
    octets.every((o) => /^(0|[1-9]\d{0,2})$/.test(o) && Number(o) <= 255)
  );
}

/** Properties for {@link EntryAddress}. */
export interface EntryAddressProps {
  /** Public port of the entry. Default: 8443. */
  readonly port?: number;
  /**
   * Allocation id (`eipalloc-...`) of the entry's Elastic IP. The address is
   * allocated before anything else, by the addresses stack
   * (`platform/addresses/`), and handed in: nothing here allocates one.
   */
  readonly allocationId: string;
  /** The address of that Elastic IP. */
  readonly ipAddress: string;
}

/**
 * The public address of the unified entry: an Elastic IP that already exists,
 * and the origin derived from it.
 *
 * The address is part of the token issuer and of every certificate, and the
 * shared identity provider registers the other product's callback before that
 * product is deployed, so both addresses must be known before the first stack.
 * They are therefore allocated by their own stack and only named here; this
 * construct creates no resource, and a redeployment cannot move the entry.
 *
 * Separate from {@link PublicEntry} so that the identity provider can be given the
 * origin before the entry exists (the entry needs the identity provider's address,
 * the identity provider needs the entry's origin).
 */
export class EntryAddress extends SCLConstruct {
  /** The Elastic IP address. */
  public readonly ipAddress: string;
  /** Allocation id, for the load balancer's subnet mapping. */
  public readonly allocationId: string;
  /** Public port. */
  public readonly port: number;
  /** `https://<ip>:<port>`. */
  public readonly origin: string;

  constructor(scope: Construct, id: string, props: EntryAddressProps) {
    super(scope, id);
    this.port = props.port ?? ENTRY_DEFAULT_PORT;
    if (
      !cdk.Token.isUnresolved(this.port) &&
      (this.port < 1024 || this.port > 65535)
    ) {
      throw new Error(
        `Entry port must be between 1024 and 65535, got ${this.port}`,
      );
    }
    if (
      !cdk.Token.isUnresolved(props.allocationId) &&
      !ALLOCATION_ID.test(props.allocationId)
    ) {
      throw new Error(
        `The entry's allocation id must be an Elastic IP allocation id (eipalloc-...), got "${props.allocationId}"`,
      );
    }
    if (
      !cdk.Token.isUnresolved(props.ipAddress) &&
      !isIpv4Address(props.ipAddress)
    ) {
      throw new Error(
        `The entry's address must be an IPv4 address, got "${props.ipAddress}"`,
      );
    }
    this.allocationId = props.allocationId;
    this.ipAddress = props.ipAddress;
    this.origin = entryOrigin(this.ipAddress, this.port);
  }
}
