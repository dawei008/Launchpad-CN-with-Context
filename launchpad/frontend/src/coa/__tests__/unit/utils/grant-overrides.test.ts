// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

import { columnDenylistRowsToMap } from "../../../utils/grant-overrides";

describe("columnDenylistRowsToMap", () => {
  it("converts rows into a wire map", () => {
    expect(
      columnDenylistRowsToMap([
        { table: "customers", columns: ["ssn", "credit_card"] },
        { table: "orders", columns: ["internal_cost"] },
      ]),
    ).toEqual({
      customers: ["ssn", "credit_card"],
      orders: ["internal_cost"],
    });
  });

  it("trims table names and columns", () => {
    expect(
      columnDenylistRowsToMap([
        { table: "  customers  ", columns: [" ssn ", " credit_card "] },
      ]),
    ).toEqual({ customers: ["ssn", "credit_card"] });
  });

  it("drops rows with a blank table name", () => {
    expect(
      columnDenylistRowsToMap([{ table: "  ", columns: ["ssn"] }]),
    ).toEqual({});
  });

  it("keeps a row that names a table and denies no column, as an entry with no column", () => {
    // What opens a registered view to a principal with a column denylist: the
    // entry says nothing is denied on it. Dropping the row would leave the view closed.
    expect(
      columnDenylistRowsToMap([
        { table: "customers", columns: ["ssn"] },
        { table: "sales.customers_v", columns: [] },
        { table: " orders_v ", columns: ["", "  "] },
      ]),
    ).toEqual({ customers: ["ssn"], "sales.customers_v": [], orders_v: [] });
  });

  it("de-duplicates columns within a row", () => {
    expect(
      columnDenylistRowsToMap([
        { table: "customers", columns: ["ssn", "ssn", "credit_card"] },
      ]),
    ).toEqual({ customers: ["ssn", "credit_card"] });
  });

  it("adds up the rows that name one table: a later row never lifts what an earlier one denies", () => {
    expect(
      columnDenylistRowsToMap([
        { table: "customers", columns: ["ssn"] },
        { table: "customers", columns: ["credit_card", "ssn"] },
        { table: " customers ", columns: [] },
      ]),
    ).toEqual({ customers: ["ssn", "credit_card"] });
  });
});
