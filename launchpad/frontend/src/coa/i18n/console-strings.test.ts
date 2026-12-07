// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

// The console renders these API values and validation messages through the
// catalogue, so each one must read as Chinese when the UI language is zh-CN and
// keep its English wording when it is en.

import { describe, expect, it } from "vitest";
import { ApiError } from "@components/ApiClientProvider";
import {
  formatAppMessage,
  formatEnglishMessage,
  type AppMessage,
  type AppMessageValues,
} from "./appMessages";
import type { AppTranslate, SupportedLocale } from "./LocaleProvider";
import {
  localizeNamespaceStatus,
  localizeVkgHealth,
  namespaceSwitcherName,
} from "@utils/namespace-status";
import { localizePrincipalType } from "@utils/principal-type";
import { localizeRoleDescription, localizeRoleName } from "@utils/role-text";
import { localizeOntologyType } from "@utils/ontology-display";
import {
  validateClassification,
  validateTopic,
} from "@utils/extraction-vocabulary";
import { validateS3Prefix } from "@utils/helpers";
import { localizeTraceStatus } from "@components/Chat/step-labels";
import { describePlaygroundError } from "@components/Chat/playground-errors";
import {
  PLAYGROUND_STREAM_ENDED_MESSAGE,
  PLAYGROUND_UNAVAILABLE_MESSAGE,
} from "@api-hooks/use-playground-stream";
import { proposalStatusText } from "../pages/OntologyPage";
import { describeSaveFailure } from "../pages/ontology/induce/ProposalDetail";

function translator(locale: SupportedLocale): AppTranslate {
  return (message: AppMessage, values?: AppMessageValues) =>
    formatAppMessage(locale, message, values);
}

const en = translator("en");
const zh = translator("zh-CN");

describe("namespace and VKG status", () => {
  it("names each namespace status in both languages", () => {
    expect(localizeNamespaceStatus("ACTIVE", en)).toBe("Active");
    expect(localizeNamespaceStatus("ACTIVE", zh)).toBe("已启用");
    expect(localizeNamespaceStatus("DELETE_FAILED", zh)).toBe("删除失败");
  });

  it("keeps an unknown status raw and an absent one as a dash", () => {
    expect(localizeNamespaceStatus("SOMETHING_NEW", zh)).toBe("SOMETHING_NEW");
    expect(localizeNamespaceStatus(undefined, zh)).toBe("—");
  });

  it("builds the switcher name from loading, the namespace, or the reason", () => {
    const none = { isLoading: false, current: undefined };
    expect(
      namespaceSwitcherName({ ...none, unavailable: "not-found" }, en),
    ).toBe("Not found or not accessible");
    expect(
      namespaceSwitcherName({ ...none, unavailable: "not-found" }, zh),
    ).toBe("未找到或无权访问");
    expect(namespaceSwitcherName({ ...none, unavailable: "error" }, en)).toBe(
      "Could not be loaded",
    );
    expect(namespaceSwitcherName({ ...none, unavailable: "error" }, zh)).toBe(
      "无法加载",
    );
    expect(namespaceSwitcherName({ ...none, unavailable: undefined }, en)).toBe(
      "—",
    );
    // Still resolving: no reason yet, even if one is passed.
    expect(
      namespaceSwitcherName(
        { isLoading: true, current: undefined, unavailable: "not-found" },
        en,
      ),
    ).toBe("Loading…");
    // A current namespace wins over any reason.
    expect(
      namespaceSwitcherName(
        {
          isLoading: false,
          current: { name: "sales", displayName: "Sales" },
          unavailable: "not-found",
        },
        en,
      ),
    ).toBe("Sales");
    expect(
      namespaceSwitcherName(
        {
          isLoading: false,
          current: { name: "sales" },
          unavailable: undefined,
        },
        en,
      ),
    ).toBe("sales");
  });

  it("names each VKG health status in both languages", () => {
    expect(localizeVkgHealth("DEGRADED", en)).toBe("Degraded");
    expect(localizeVkgHealth("DEGRADED", zh)).toBe("降级");
    expect(localizeVkgHealth("UNKNOWN", zh)).toBe("未知");
    expect(localizeVkgHealth("UNAVAILABLE", zh)).toBe("不可用");
    expect(localizeVkgHealth("PROVISIONING", zh)).toBe("创建中");
    expect(localizeVkgHealth("HEALTHY", zh)).toBe("正常");
  });
});

describe("principal and ontology type", () => {
  it("names User and Group in both languages", () => {
    expect(localizePrincipalType("User", en)).toBe("User");
    expect(localizePrincipalType("User", zh)).toBe("用户");
    expect(localizePrincipalType("Group", zh)).toBe("用户组");
    expect(localizePrincipalType(undefined, zh)).toBe("—");
  });

  it("names the API ontology types in both languages", () => {
    expect(localizeOntologyType("user_created", en)).toBe("Uploaded");
    expect(localizeOntologyType("user_created", zh)).toBe(
      formatAppMessage("zh-CN", "Uploaded"),
    );
    expect(localizeOntologyType("induced", zh)).toBe(
      formatAppMessage("zh-CN", "Induced"),
    );
  });
});

describe("built-in roles", () => {
  // What the deployment seeds (coa/infra authnz-stack): the English console
  // reads exactly as the API's own text.
  const seeded: ReadonlyArray<[string, string, string]> = [
    ["namespace-owner", "Namespace Owner", "Full control within a namespace"],
    [
      "namespace-maintainer",
      "Namespace Maintainer",
      "Full control within a namespace",
    ],
    [
      "data-steward",
      "Data Steward",
      "Manage data sources, ontologies, metrics, and documents within a namespace",
    ],
    ["data-analyst", "Data Analyst", "Query and read access within a namespace"],
    [
      "platform-admin",
      "Platform Admin",
      "Full access to all resources across all namespaces",
    ],
    [
      "platform-viewer",
      "Platform Viewer",
      "Read-only access across all namespaces",
    ],
  ];

  it("keeps the seeded English name and description of each", () => {
    for (const [roleId, name, description] of seeded) {
      expect(localizeRoleName(roleId, name, en)).toBe(name);
      expect(localizeRoleDescription(roleId, description, en)).toBe(description);
    }
  });

  it("leaves the English console with the API's own text", () => {
    expect(localizeRoleName("platform-viewer", "Viewer", en)).toBe("Viewer");
    expect(
      localizeRoleDescription("platform-viewer", "Read-only platform access", en),
    ).toBe("Read-only platform access");
    // Nothing from the API: the seeded wording.
    expect(localizeRoleName("ontology-analyst", undefined, en)).toBe(
      "Ontology Analyst",
    );
  });

  it("names each in Chinese, whatever the API's English text is", () => {
    expect(localizeRoleName("data-analyst", "Data Analyst", zh)).toBe(
      "数据分析师",
    );
    expect(localizeRoleName("ontology-analyst", "Ontology Analyst", zh)).toBe(
      "本体分析师",
    );
    expect(localizeRoleName("data-steward", undefined, zh)).toBe("数据管理员");
    expect(localizeRoleName("namespace-owner", "anything", zh)).toBe(
      "数据域所有者",
    );
    for (const [roleId, name, description] of seeded) {
      expect(localizeRoleName(roleId, name, zh)).not.toBe(name);
      expect(localizeRoleDescription(roleId, description, zh)).not.toBe(
        description,
      );
    }
  });

  it("says what the ontology analyst sees and does not see", () => {
    const text = localizeRoleDescription("ontology-analyst", undefined, zh);
    expect(text).toContain("本体");
    expect(text).toContain("只读");
    expect(text).toContain("SQL 仍不显示");
    // The plain analyst's description does not promise the ontology.
    expect(
      localizeRoleDescription("data-analyst", undefined, zh),
    ).not.toContain("本体");
  });

  it("shows a role it does not know as the API gave it", () => {
    expect(localizeRoleName("custom-auditor", "Auditor", zh)).toBe("Auditor");
    expect(localizeRoleDescription("custom-auditor", "Reads logs", zh)).toBe(
      "Reads logs",
    );
    expect(localizeRoleName("custom-auditor", undefined, zh)).toBe(
      "custom-auditor",
    );
    expect(localizeRoleDescription("custom-auditor", undefined, zh)).toBe(
      undefined,
    );
    expect(localizeRoleName(undefined, undefined, zh)).toBe("—");
  });
});

describe("trace step status", () => {
  it("names allow and the other recorded statuses", () => {
    expect(localizeTraceStatus(en, "allow")).toBe("Resolved");
    expect(localizeTraceStatus(zh, "allow")).toBe("已解析");
    expect(localizeTraceStatus(zh, "succeeded")).toBe("已解析");
    expect(localizeTraceStatus(zh, "timeout")).toBe("超时");
    expect(localizeTraceStatus(zh, "denied")).toBe("已拒绝");
  });

  it("says why a statement that was not a data query was left", () => {
    // The status is all a reader without the schema rights sees of the step.
    expect(localizeTraceStatus(en, "not_a_data_query")).toBe(
      "Skipped: not a data query",
    );
    expect(localizeTraceStatus(zh, "not_a_data_query")).toBe(
      "已跳过：不是数据查询",
    );
  });
});

describe("proposal status", () => {
  it("names a cancelled proposal in both languages", () => {
    expect(proposalStatusText("cancelled", en)).toBe("cancelled");
    expect(proposalStatusText("cancelled", zh)).toBe("已取消");
    expect(proposalStatusText("pending", zh)).toBe("待处理");
  });
});

describe("Playground errors", () => {
  it("shows the access deny in Chinese without a retry", () => {
    const text = describePlaygroundError(
      "AccessDenied",
      "Access denied",
      "zh-CN",
      zh,
    );
    expect(text.summary).toBe("访问被拒绝");
    // The server says two words on purpose. What they mean, and what to do
    // next, is the console's to say.
    expect(text.detail).toBe(
      "这个请求被访问规则拦下了：它要读的表、列或指标不在你的授权范围内，或者你没有查询这个数据域的权限。需要的话，请联系数据域的所有者。",
    );
    expect(text.retryable).toBe(false);
  });

  it("tells a statement the database refused apart from a data source that is unavailable", () => {
    const server =
      "Metric 'order_count': the statement failed on the database (OperationalError)";
    const refused = describePlaygroundError(
      "StatementFailedError",
      server,
      "zh-CN",
      zh,
    );
    // Asking again does not change a wrong statement: no retry is offered.
    expect(refused).toEqual({
      summary: "语句在数据库上执行失败",
      detail: server,
      retryable: false,
    });
    const english = describePlaygroundError(
      "StatementFailedError",
      server,
      "en",
      en,
    );
    expect(english.summary).toBe(server);
    expect(english.detail).toContain("The data source is reachable");
    const unavailable = describePlaygroundError(
      "DataSourceUnavailableError",
      "Metric 'order_count' execution failed: ConnectionRefusedError",
      "zh-CN",
      zh,
    );
    expect(unavailable.summary).toBe("某个数据源不可用");
    expect(unavailable.retryable).toBe(true);
  });

  it("says in Chinese that a request to change data was refused, once", () => {
    const server =
      "This request would change data. The data service only reads data, so nothing was run and no data was changed.";
    const text = describePlaygroundError("ReadOnlyError", server, "zh-CN", zh);
    expect(text).toEqual({
      summary:
        "这个请求做不了：它要修改数据，而数据语义中心只读取数据。没有执行任何语句，数据没有变化。",
      detail: undefined,
      retryable: false,
    });
  });

  it("keeps the English server sentence as the English headline", () => {
    const text = describePlaygroundError(
      "AccessDenied",
      "Access denied",
      "en",
      en,
    );
    expect(text).toEqual({
      summary: "Access denied",
      detail:
        "This request was stopped by the access rules: the tables, columns or metrics it reads are outside your grant, or you may not query this namespace. Ask the namespace owner if you need access.",
      retryable: false,
    });
  });

  it("keeps the server's detail under the Chinese summary", () => {
    const server =
      "table reference 'customers' is ambiguous: it could be any of customers";
    const text = describePlaygroundError(
      "AmbiguousReferenceError",
      server,
      "zh-CN",
      zh,
    );
    expect(text.summary).toBe("问题中的某张表匹配到多个数据源");
    expect(text.detail).toBe(server);
  });

  it("maps the timeout and internal errors and lets them be retried", () => {
    const timeout = describePlaygroundError(
      "TimeoutError",
      "Query resolution timed out",
      "zh-CN",
      zh,
    );
    expect(timeout.summary).toBe("查询解析超时");
    expect(timeout.retryable).toBe(true);
    expect(
      describePlaygroundError(
        "InternalError",
        "Query resolution failed",
        "zh-CN",
        zh,
      ).summary,
    ).toBe("查询解析失败");
  });

  it("shows the entry's end of a silent answer as a retryable time-out", () => {
    // What the entry writes into a stream that stopped arriving (entry.md §12): type TimeoutError, its own
    // sentence as the message.
    const sentence =
      "The answer stopped arriving and was ended after 780 seconds of silence. Please ask again.";
    const en = translator("en");
    expect(describePlaygroundError("TimeoutError", sentence, "en", en)).toEqual(
      {
        summary: sentence,
        retryable: true,
      },
    );
    expect(
      describePlaygroundError("TimeoutError", sentence, "zh-CN", zh),
    ).toEqual({
      summary: "查询解析超时",
      detail: sentence,
      retryable: true,
    });
  });

  it("uses the catalogue's wording for transport failures in Chinese", () => {
    expect(
      describePlaygroundError("StreamError", "", "zh-CN", zh).summary,
    ).toBe("请求失败");
    expect(
      describePlaygroundError("InvalidResponse", "", "zh-CN", zh).summary,
    ).toBe("收到的服务器响应格式有误");
    expect(zh("Choose which edits to save")).toBe("选择要保存的编辑");
  });

  it("shows an interrupted answer in Chinese and offers a retry", () => {
    const text = describePlaygroundError(
      "StreamEnded",
      PLAYGROUND_STREAM_ENDED_MESSAGE,
      "zh-CN",
      zh,
    );
    expect(text.summary).toBe("回答在完成前中断了。请再问一次。");
    expect(text.detail).toBeUndefined();
    expect(text.retryable).toBe(true);
  });

  it("shows a service that is starting in Chinese and offers a retry", () => {
    // The entry's sentence for a request AgentCore had no environment for yet
    // (coa/entry agentcore.py STARTING_MESSAGE; the entry's tests compare the two).
    const text = describePlaygroundError(
      "RuntimeStarting",
      "The service is starting. Ask again in a moment.",
      "zh-CN",
      zh,
    );
    expect(text.summary).toBe("服务正在启动。请稍后再问一次。");
    expect(text.detail).toBeUndefined();
    expect(text.retryable).toBe(true);
  });

  it("shows the Playground-unavailable error in Chinese without a retry", () => {
    const text = describePlaygroundError(
      "PlaygroundUnavailable",
      PLAYGROUND_UNAVAILABLE_MESSAGE,
      "zh-CN",
      zh,
    );
    expect(text.summary).toBe(
      "此环境中演练场的查询服务尚不可用，因此无法发送问题。",
    );
    expect(text.detail).toBeUndefined();
    expect(text.retryable).toBe(false);
  });

  it("falls back to the server text for an unknown type", () => {
    expect(
      describePlaygroundError("BrandNewError", "Something odd", "zh-CN", zh),
    ).toEqual({ summary: "Something odd", retryable: true });
  });
});

describe("validation messages", () => {
  it("validates extraction labels and topics in both languages", () => {
    expect(validateClassification(" ", [], en)).toBe("Enter a label.");
    expect(validateClassification(" ", [], zh)).toBe("请输入标签。");
    expect(validateClassification("Dress", ["dress"], zh)).toBe(
      "“Dress”与你已添加的标签重复。",
    );
    expect(validateClassification("x".repeat(129), [], zh)).toBe(
      "标签不能超过 128 个字符。",
    );
    expect(validateTopic(" ", [], zh)).toBe("请输入主题名称。");
    expect(validateTopic("Gala", ["gala"], zh)).toBe(
      "“Gala”与你已添加的主题重复。",
    );
  });

  it("keeps the English wording with the English formatter", () => {
    expect(
      validateClassification("x".repeat(129), [], formatEnglishMessage),
    ).toBe("Labels must be 128 characters or fewer.");
    expect(validateS3Prefix("/docs", formatEnglishMessage)).toBe(
      "S3 prefix must not start with a slash.",
    );
  });

  it("validates S3 prefixes in Chinese", () => {
    expect(validateS3Prefix("/docs", zh)).toBe("S3 前缀不能以斜杠开头。");
    expect(validateS3Prefix("a/../b", zh)).toBe("S3 前缀不能包含“..”。");
    expect(validateS3Prefix("s3://bucket/x", zh)).toBe(
      "S3 前缀不能以“s3://”开头。",
    );
    expect(validateS3Prefix("docs?", zh)).toBe("S3 前缀包含无效字符。");
    expect(validateS3Prefix("docs/2026", zh)).toBe("");
  });
});

describe("proposal save failures", () => {
  it("explains a refused save in Chinese and keeps the server sentence", () => {
    const error = new ApiError(409, "Conflict", "Proposal is not editable.");
    expect(describeSaveFailure(error, zh)).toBe(
      "服务器拒绝了这次保存：Proposal is not editable. 不做修改直接重试会以同样的方式失败。",
    );
  });

  it("keeps the English wording with the English formatter", () => {
    const error = new ApiError(503, "ServiceUnavailable", "Store unavailable.");
    expect(describeSaveFailure(error, formatEnglishMessage)).toBe(
      "Store unavailable. Nothing was saved, so you can retry this save as-is.",
    );
    expect(describeSaveFailure("odd", zh)).toBe("保存提案更改失败");
  });
});
