// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

import React, { useCallback, useEffect, useMemo, useState } from "react";
import { useNavigate, useParams } from "react-router-dom";
import { useBreadcrumbTrail } from "@api-hooks/use-breadcrumb-trail";
import { useDataPermission } from "@api-hooks/use-data-permission";
import { ActionNotInRole, ReadingOwnRoles } from "@components/ActionNotInRole";
import { useNamespace } from "@api-hooks/use-namespace";
import Form from "@cloudscape-design/components/form";
import FormField from "@cloudscape-design/components/form-field";
import Input from "@cloudscape-design/components/input";
import Textarea from "@cloudscape-design/components/textarea";
import Select from "@cloudscape-design/components/select";
import Autosuggest from "@cloudscape-design/components/autosuggest";
import Button from "@cloudscape-design/components/button";
import SpaceBetween from "@cloudscape-design/components/space-between";
import Container from "@cloudscape-design/components/container";
import Header from "@cloudscape-design/components/header";
import Alert from "@cloudscape-design/components/alert";
import AttributeEditor from "@cloudscape-design/components/attribute-editor";
import Grid from "@cloudscape-design/components/grid";
import {
  useCreateMetric,
  useGetMetric,
  useUpdateMetric,
} from "../api-hooks/use-metrics";
import type {
  CreateMetricInput,
  MetricDefinition,
  MetricDialect,
} from "../api-hooks/use-metrics";
import type { TimeGrain, SqlDialect } from "@coa/control-plane-client";
import {
  ReviewStatus,
  SourceType,
  SqlDialect as SqlDialectEnum,
} from "@coa/control-plane-client";
import {
  isMetricDefinitionWithheld,
  isMetricExpressionWithheld,
} from "../api-hooks/metric-withheld";
import { useListSources } from "../api-hooks/use-list-sources";
import { useListSourceTables } from "../api-hooks/use-list-source-tables";
import { useApiClient } from "@components/ApiClientProvider";
import { searchEntities } from "../services/ontology-engine";
import { isSubmitEnter } from "@utils/keyboard";
import { METRIC_NAME_RE } from "@utils/metric-name";
import { useAppI18n } from "../i18n/LocaleProvider";
import type { AppMessage } from "../i18n/appMessages";

/** `MetricLabel` in metric-service.smithy: 1-256 code points after NFC. */
const LABEL_MAX_LENGTH = 256;

// The dialects a new expression can be labelled with: the engines a data source
// can be. Snowflake and Databricks are not on the list (no data source of
// either kind can be added), and SQL Server is not on it: whatever is chosen,
// the expression is read as Trino SQL, so a T-SQL entry would only invite T-SQL.
const DIALECT_OPTIONS: Array<{ value: SqlDialect; label: string }> = [
  { value: SqlDialectEnum.POSTGRESQL, label: "PostgreSQL" },
  { value: SqlDialectEnum.TRINO, label: "Trino" },
  { value: SqlDialectEnum.REDSHIFT, label: "Redshift" },
  { value: SqlDialectEnum.MYSQL, label: "MySQL" },
];

/** The option a row shows as selected. A metric saved with a dialect that is
 *  not offered (any more) shows that dialect, and keeps it unless the reader
 *  picks another: showing the first option instead would misname what is stored. */
export function dialectOption(dialect: string): {
  value: string;
  label: string;
} {
  return (
    DIALECT_OPTIONS.find((o) => o.value === dialect) ?? {
      value: dialect,
      label: dialect,
    }
  );
}

// A stored dialect can be mis-cased, and the Select matches values case-sensitively:
// upper-case a known dialect, and leave an unknown one untouched.
const _DIALECT_VALUES: string[] = DIALECT_OPTIONS.map((o) => o.value);
export const normalizeLoadedDialect = (raw: string): string => {
  if (!raw) return "";
  const upper = raw.toUpperCase();
  return _DIALECT_VALUES.includes(upper) ? upper : raw;
};

const TIME_GRAIN_OPTIONS: Array<{ value: string; label: AppMessage }> = [
  { value: "", label: "None" },
  { value: "DAY", label: "Day" },
  { value: "WEEK", label: "Week" },
  { value: "MONTH", label: "Month" },
  { value: "QUARTER", label: "Quarter" },
  { value: "YEAR", label: "Year" },
];

interface DialectRow {
  dialect: string;
  expression: string;
}

/** The page's place: the namespace, its metrics, then the metric or "Create". */
function formTrail(
  nsName: string,
  namespaceId: string | undefined,
  metricName: string | undefined,
  isEdit: boolean,
  t: ReturnType<typeof useAppI18n>["t"],
) {
  return [
    { text: nsName, href: `/namespaces/${namespaceId}`, namespaceId },
    { text: t("Ontology") },
    {
      text: t("Metrics"),
      href: `/namespaces/${namespaceId}/metrics`,
      namespaceId,
    },
    ...(isEdit
      ? [
          {
            text: metricName ?? "",
            href: `/namespaces/${namespaceId}/metrics/${metricName}`,
            namespaceId,
          },
          { text: t("Edit") },
        ]
      : [{ text: t("Create") }]),
  ];
}

/**
 * Creating or changing a metric. A reader whose role does not manage metrics
 * reaches this page only by its address, and is told so in place of the form.
 */
export const MetricForm: React.FC = () => {
  const { namespaceId } = useParams<{ namespaceId: string }>();
  const mayManage = useDataPermission("manageMetric", namespaceId);
  if (mayManage.pending) return <ReadingOwnRoles />;
  return mayManage.denied ? (
    <MetricFormRefused reason={mayManage.reason ?? ""} />
  ) : (
    <MetricFormFields />
  );
};

const MetricFormRefused: React.FC<{ reason: string }> = ({ reason }) => {
  const { t } = useAppI18n();
  const { namespaceId, metricName } = useParams<{
    namespaceId: string;
    metricName: string;
  }>();
  const isEdit = !!metricName && metricName !== "create";
  const { name: nsName } = useNamespace(namespaceId);
  useBreadcrumbTrail(formTrail(nsName, namespaceId, metricName, isEdit, t));
  const metrics = `/namespaces/${namespaceId}/metrics`;
  return (
    <SpaceBetween size="l">
      <Header variant="h1">
        {isEdit
          ? t("Edit {name}", { name: metricName ?? "" })
          : t("Create metric")}
      </Header>
      <ActionNotInRole
        header={
          isEdit
            ? t("You cannot change this metric")
            : t("You cannot create a metric")
        }
        reason={reason}
        back={
          isEdit
            ? {
                href: `${metrics}/${encodeURIComponent(metricName ?? "")}`,
                text: t("Back to the metric"),
              }
            : { href: metrics, text: t("Back to metrics") }
        }
      />
    </SpaceBetween>
  );
};

const MetricFormFields: React.FC = () => {
  const { t } = useAppI18n();
  const navigate = useNavigate();
  const { namespaceId, metricName } = useParams<{
    namespaceId: string;
    metricName: string;
  }>();

  const isEdit = !!metricName && metricName !== "create";

  const { data: existingData } = useGetMetric(
    namespaceId ?? "",
    isEdit ? metricName : "",
  );

  const createMutation = useCreateMetric(namespaceId ?? "");
  const updateMutation = useUpdateMetric(namespaceId ?? "", metricName ?? "");

  const { name: nsName } = useNamespace(namespaceId);
  useBreadcrumbTrail(formTrail(nsName, namespaceId, metricName, isEdit, t));

  const [name, setName] = useState("");
  const [description, setDescription] = useState("");
  const [dataSourceId, setDataSourceId] = useState("");
  const [sourceTable, setSourceTable] = useState("");
  const [defaultTimeGrain, setDefaultTimeGrain] = useState("");
  const [unit, setUnit] = useState("");
  const [returnType, setReturnType] = useState("");
  // Display-only label. UpdateMetric is a full replace, so the stored label is
  // loaded here and sent back as it is, or a save would clear it. A field that
  // is empty or only whitespace sends no label (an empty string is rejected by
  // the 1-256 rule), so clearing the field and saving removes the label.
  const [label, setLabel] = useState("");
  // Spread into an array to count code points, not UTF-16 units, as the
  // service counts them after NFC.
  const labelLength = [...label.normalize("NFC")].length;
  // The service's own rule for a name it creates. Not asked of a metric that
  // exists: its name cannot be changed here, and an imported one may be outside it.
  const nameError =
    !isEdit && name.trim() !== "" && !METRIC_NAME_RE.test(name.trim())
      ? t(
          "Enter a name of 1 to 128 characters: letters, digits and underscores, starting with a letter. A name in Chinese goes in the display label.",
        )
      : "";
  const labelError =
    labelLength > LABEL_MAX_LENGTH
      ? t("Display label must be {max} characters or fewer", {
          max: LABEL_MAX_LENGTH,
        })
      : undefined;

  const { data: sourcesData } = useListSources(
    namespaceId ?? "",
    SourceType.DATABASE,
  );
  const sourceOptions = useMemo(() => {
    const items = sourcesData?.pages.flatMap((p) => p.items ?? []) ?? [];
    return items
      .filter((s) => s.status === "APPROVED" || s.status === "COMPLETED")
      .map((s) => ({
        value: s.sourceId ?? "",
        label: s.name ?? s.sourceId ?? "",
      }));
  }, [sourcesData]);

  // Only what a steward approved: a rejected table or view, or one still
  // waiting for review, is not something a metric is written over.
  const { data: tablesData, isFetching: tablesFetching } = useListSourceTables(
    namespaceId ?? "",
    dataSourceId,
    ReviewStatus.APPROVED,
  );
  const tableOptions = useMemo(() => {
    const items = tablesData?.items ?? [];
    return items.map((t) => ({
      value: t.name ?? t.tableId ?? "",
      label: t.name ?? t.tableId ?? "",
    }));
  }, [tablesData]);
  // A metric saved over a table that is no longer approved keeps showing the
  // table it has; the list still offers the approved ones only.
  const selectedTable =
    tableOptions.find((o) => o.value === sourceTable) ??
    (sourceTable ? { value: sourceTable, label: sourceTable } : null);

  const [dialects, setDialects] = useState<DialectRow[]>([
    { dialect: SqlDialectEnum.POSTGRESQL, expression: "" },
  ]);
  const [synonyms, setSynonyms] = useState<string[]>([]);
  const [synonymInput, setSynonymInput] = useState("");
  const [instructions, setInstructions] = useState("");
  const [examples, setExamples] = useState<Array<{ value: string }>>([]);
  const [ontologyConcepts, setOntologyConcepts] = useState<string[]>([]);
  // Whether the user added or removed a concept.
  const [conceptsTouched, setConceptsTouched] = useState(false);
  const changeConcepts = (next: string[]) => {
    setConceptsTouched(true);
    setOntologyConcepts(next);
  };
  const [conceptInput, setConceptInput] = useState("");
  const [conceptOptions, setConceptOptions] = useState<
    Array<{ value: string; label: string; description?: string }>
  >([]);
  const [conceptLoading, setConceptLoading] = useState(false);
  const [conceptError, setConceptError] = useState<string | null>(null);
  const [formError, setFormError] = useState<string | null>(null);
  const [warnings, setWarnings] = useState<string[]>([]);

  const apiClient = useApiClient();
  const timeGrainOptions = useMemo(
    () =>
      TIME_GRAIN_OPTIONS.map((option) => ({
        ...option,
        label: t(option.label),
      })),
    [t],
  );

  const handleConceptSearch = useCallback(
    async (text: string) => {
      if (!text.trim() || !namespaceId) {
        setConceptOptions([]);
        return;
      }
      setConceptLoading(true);
      setConceptError(null);
      try {
        const hits = await searchEntities(apiClient, namespaceId, text, {
          kind: "class",
          exclude_ontology_id: "urn:coa:vocab#GovernedMetrics",
          limit: 15,
        });
        setConceptOptions(
          hits.map((h) => ({
            value: h.uri,
            label: h.label,
            description: h.uri,
          })),
        );
      } catch (err) {
        setConceptOptions([]);
        setConceptError(
          err instanceof Error
            ? err.message
            : t("Failed to search ontology classes"),
        );
      } finally {
        setConceptLoading(false);
      }
    },
    [apiClient, namespaceId, t],
  );

  useEffect(() => {
    if (isEdit && existingData?.metric) {
      // eslint-disable-next-line @typescript-eslint/no-explicit-any
      const m = existingData.metric as Record<string, any>;
      setName(m.name ?? "");
      setDescription(m.description ?? "");
      setDataSourceId(m.dataSourceId ?? "");
      setSourceTable(m.sourceTable ?? "");
      setDefaultTimeGrain(m.defaultTimeGrain ?? "");
      setUnit(m.unit ?? "");
      setReturnType(m.returnType ?? "");
      setLabel(typeof m.label === "string" ? m.label : "");
      setDialects(
        // eslint-disable-next-line @typescript-eslint/no-explicit-any
        (m.expression?.dialects ?? []).map((d: any) => ({
          dialect: normalizeLoadedDialect(d.dialect ?? ""),
          expression: d.expression ?? "",
        })),
      );
      if (m.aiContext?.synonyms) {
        setSynonyms(m.aiContext.synonyms);
      }
      if (m.aiContext?.instructions) {
        setInstructions(m.aiContext.instructions);
      }
      if (m.aiContext?.examples) {
        setExamples(m.aiContext.examples.map((e: string) => ({ value: e })));
      }
      if (m.ontologyConcepts) setOntologyConcepts(m.ontologyConcepts);
    }
  }, [isEdit, existingData]);

  // The server withholds a metric's SQL and source table from a caller without
  // source-schema visibility (or when it cannot evaluate that right). Saving
  // such a form would write the blanks back over the stored definition, so the
  // edit is blocked instead.
  // The same holds for a caller whose grant restricts tables or columns, who is
  // given the names and not the expression.
  const withheldReason = useMemo<AppMessage | null>(() => {
    if (!isEdit || !existingData?.metric) return null;
    const metric = existingData.metric as MetricDefinition;
    if (isMetricDefinitionWithheld(metric))
      return "This metric's definition is hidden for your role, so it can't be edited.";
    if (isMetricExpressionWithheld(metric))
      return "This metric's expression is not shown to you, because your access to this data domain carries a table or column restriction, so it can't be edited here.";
    return null;
  }, [isEdit, existingData]);
  const definitionWithheld = withheldReason !== null;

  // The server leaves `ontologyConcepts` out both when a metric has none and
  // when the caller's role cannot see them, so the form cannot tell the two
  // apart from the response alone.
  const loadedHadConcepts = Boolean(
    isEdit &&
    existingData?.metric &&
    Object.prototype.hasOwnProperty.call(
      existingData.metric,
      "ontologyConcepts",
    ),
  );

  const handleSubmit = () => {
    setFormError(null);
    setWarnings([]);

    if (withheldReason) {
      setFormError(t(withheldReason));
      return;
    }

    if (!name.trim()) {
      setFormError(t("Name is required"));
      return;
    }
    if (nameError) {
      setFormError(nameError);
      return;
    }
    if (labelError) {
      setFormError(labelError);
      return;
    }
    if (!description.trim()) {
      setFormError(t("Description is required"));
      return;
    }
    if (!dataSourceId.trim()) {
      setFormError(t("Data source is required"));
      return;
    }
    if (!sourceTable.trim()) {
      setFormError(t("Source table is required"));
      return;
    }
    const validDialects = dialects.filter(
      (d) => d.dialect && d.expression.trim(),
    );
    if (validDialects.length === 0) {
      setFormError(t("At least one dialect expression is required"));
      return;
    }

    const input: CreateMetricInput = {
      name: name.trim(),
      description: description.trim(),
      dataSourceId: dataSourceId.trim(),
      sourceTable: sourceTable.trim(),
      expression: {
        dialects: validDialects as MetricDialect[],
      },
      ...(defaultTimeGrain && {
        defaultTimeGrain: defaultTimeGrain as TimeGrain,
      }),
      ...(unit.trim() && { unit: unit.trim() }),
      ...(returnType.trim() && { returnType: returnType.trim() }),
      // Sent untrimmed; the service normalizes it.
      ...(label.trim() !== "" && { label }),
    };

    const exList = examples.map((e) => e.value).filter(Boolean);
    if (synonyms.length > 0 || instructions.trim() || exList.length > 0) {
      input.aiContext = {
        ...(synonyms.length > 0 && { synonyms }),
        ...(instructions.trim() && { instructions: instructions.trim() }),
        ...(exList.length > 0 && { examples: exList }),
      };
    }

    // Create: send only a non-empty list. Update: an omitted field keeps the
    // stored concepts, so never send `[]` for a list the user did not change
    // and the response did not carry (it may have been withheld).
    const sendConcepts = isEdit
      ? conceptsTouched || loadedHadConcepts
      : ontologyConcepts.length > 0;
    if (sendConcepts) {
      (input as Record<string, unknown>).ontologyConcepts = ontologyConcepts;
    }

    const mutation = isEdit ? updateMutation : createMutation;
    mutation.mutate(input, {
      onSuccess: (result) => {
        if (result.warnings && result.warnings.length > 0) {
          setWarnings(result.warnings.map((w) => `${w.field}: ${w.message}`));
        }
        navigate(`/namespaces/${namespaceId}/metrics/${result.metric.name}`);
      },
      onError: (err) => {
        setFormError(err.message);
      },
    });
  };

  const isPending = createMutation.isPending || updateMutation.isPending;

  return (
    <Form
      header={
        <Header variant="h1">
          {isEdit
            ? t("Edit {name}", { name: metricName ?? "" })
            : t("Create metric")}
        </Header>
      }
      actions={
        <SpaceBetween direction="horizontal" size="xs">
          <Button
            variant="link"
            onClick={() => navigate(`/namespaces/${namespaceId}/metrics`)}
          >
            {t("Cancel")}
          </Button>
          <Button
            variant="primary"
            onClick={handleSubmit}
            loading={isPending}
            disabled={definitionWithheld}
          >
            {isEdit ? t("Save changes") : t("Create metric")}
          </Button>
        </SpaceBetween>
      }
      errorText={formError}
    >
      <SpaceBetween size="l">
        {withheldReason && (
          <Alert type="info" data-testid="metric-definition-withheld">
            {t(withheldReason)}
          </Alert>
        )}
        {warnings.length > 0 && (
          <Alert type="warning" dismissible onDismiss={() => setWarnings([])}>
            {warnings.join("; ")}
          </Alert>
        )}

        <Container
          header={<Header variant="h2">{t("Basic information")}</Header>}
        >
          <SpaceBetween size="m">
            <FormField
              label={t("Name")}
              // The error states the same rule: said once.
              constraintText={
                nameError
                  ? undefined
                  : t(
                      "1 to 128 characters: letters, digits and underscores, starting with a letter. A name in Chinese goes in the display label.",
                    )
              }
              errorText={nameError}
            >
              <Input
                value={name}
                onChange={({ detail }) => setName(detail.value)}
                disabled={isEdit}
                placeholder={t("monthly_revenue")}
              />
            </FormField>
            <FormField
              label={t("Display label (optional)")}
              description={t(
                "Shown in the console instead of the name. Questions are not matched against it; use synonyms for that.",
              )}
              constraintText={t(
                "{count}/{max} characters, counted after Unicode NFC normalization",
                { count: labelLength, max: LABEL_MAX_LENGTH },
              )}
              errorText={labelError}
            >
              <Input
                value={label}
                onChange={({ detail }) => setLabel(detail.value)}
                placeholder={t("Monthly revenue")}
              />
            </FormField>
            <FormField label={t("Description")}>
              <Textarea
                value={description}
                onChange={({ detail }) => setDescription(detail.value)}
                placeholder={t(
                  "Total revenue from all orders in a calendar month",
                )}
              />
            </FormField>
          </SpaceBetween>
        </Container>

        <Container header={<Header variant="h2">{t("Source")}</Header>}>
          <SpaceBetween size="m">
            <FormField label={t("Data source")}>
              <Select
                selectedOption={
                  sourceOptions.find((o) => o.value === dataSourceId) ?? null
                }
                onChange={({ detail }) => {
                  const newId = detail.selectedOption.value ?? "";
                  setDataSourceId(newId);
                  if (newId !== dataSourceId) setSourceTable("");
                }}
                options={sourceOptions}
                placeholder={t("Select a data source")}
                filteringType="auto"
                loadingText={t("Loading sources")}
                empty={t("No sources available")}
              />
            </FormField>
            <FormField label={t("Source table")}>
              <Select
                selectedOption={selectedTable}
                onChange={({ detail }) =>
                  setSourceTable(detail.selectedOption.value ?? "")
                }
                options={tableOptions}
                placeholder={t("Select a table")}
                filteringType="auto"
                statusType={tablesFetching ? "loading" : "finished"}
                loadingText={t("Loading tables")}
                empty={
                  dataSourceId
                    ? t("No approved tables in this source")
                    : t("Select a data source first")
                }
                disabled={!dataSourceId}
              />
            </FormField>
            <FormField
              label={t("Default time grain (optional)")}
              description={t(
                "Default time granularity for aggregation (e.g., DAY, MONTH). Used when no grain is specified in a query.",
              )}
            >
              <Select
                selectedOption={
                  timeGrainOptions.find((o) => o.value === defaultTimeGrain) ??
                  timeGrainOptions[0]
                }
                onChange={({ detail }) =>
                  setDefaultTimeGrain(detail.selectedOption.value ?? "")
                }
                options={timeGrainOptions}
              />
            </FormField>
            <FormField
              label={t("Unit (optional)")}
              description={t(
                "Unit of measurement for the metric result (e.g., USD, claims, percentage).",
              )}
            >
              <Input
                value={unit}
                onChange={({ detail }) => setUnit(detail.value)}
                placeholder={t("currency")}
              />
            </FormField>
            <FormField
              label={t("Return type (optional)")}
              description={t(
                "Data type returned by the expression (e.g., INTEGER, DECIMAL, FLOAT).",
              )}
            >
              <Input
                value={returnType}
                onChange={({ detail }) => setReturnType(detail.value)}
                placeholder={t("xsd:decimal")}
              />
            </FormField>
          </SpaceBetween>
        </Container>

        <Container
          header={
            <Header
              variant="h2"
              description={t(
                "SQL expression to compute this metric. Whatever dialect is selected, the expression is checked and run as Trino SQL (quote a name with double quotes); the product then writes it in the dialect of the data source. A metric on a SQL Server data source is written in Trino syntax as well.",
              )}
            >
              {t("Expressions")}
            </Header>
          }
        >
          <AttributeEditor
            items={dialects}
            onAddButtonClick={() =>
              setDialects([
                ...dialects,
                { dialect: SqlDialectEnum.POSTGRESQL, expression: "" },
              ])
            }
            onRemoveButtonClick={({ detail }) => {
              const updated = [...dialects];
              updated.splice(detail.itemIndex, 1);
              setDialects(updated);
            }}
            addButtonText={t("Add dialect")}
            removeButtonText={t("Remove")}
            definition={[
              {
                label: t("Dialect"),
                control: (item, itemIndex) => (
                  <Select
                    selectedOption={dialectOption(item.dialect)}
                    onChange={({ detail }) => {
                      const updated = [...dialects];
                      updated[itemIndex] = {
                        ...updated[itemIndex],
                        dialect:
                          detail.selectedOption.value ??
                          SqlDialectEnum.POSTGRESQL,
                      };
                      setDialects(updated);
                    }}
                    options={DIALECT_OPTIONS}
                  />
                ),
              },
              {
                label: t("SQL Expression"),
                control: (item, itemIndex) => (
                  <Textarea
                    value={item.expression}
                    onChange={({ detail }) => {
                      const updated = [...dialects];
                      updated[itemIndex] = {
                        ...updated[itemIndex],
                        expression: detail.value,
                      };
                      setDialects(updated);
                    }}
                    placeholder={t("SUM(orders.total_amount)")}
                    rows={2}
                  />
                ),
              },
            ]}
          />
        </Container>

        <Container
          header={<Header variant="h2">{t("AI Context (optional)")}</Header>}
        >
          <SpaceBetween size="m">
            <FormField
              label={t("Synonyms")}
              description={t(
                "Alternative names users might use when asking about this metric.",
              )}
            >
              <SpaceBetween size="xs">
                <Grid gridDefinition={[{ colspan: 10 }, { colspan: 2 }]}>
                  <Input
                    value={synonymInput}
                    onChange={({ detail }) => setSynonymInput(detail.value)}
                    placeholder={t("Add synonym and press Enter")}
                    onKeyDown={({ detail }) => {
                      if (isSubmitEnter(detail) && synonymInput.trim()) {
                        setSynonyms([...synonyms, synonymInput.trim()]);
                        setSynonymInput("");
                      }
                    }}
                  />
                  <Button
                    onClick={() => {
                      if (synonymInput.trim()) {
                        setSynonyms([...synonyms, synonymInput.trim()]);
                        setSynonymInput("");
                      }
                    }}
                  >
                    {t("Add")}
                  </Button>
                </Grid>
                {synonyms.length > 0 && (
                  <SpaceBetween direction="horizontal" size="xs">
                    {synonyms.map((s, i) => (
                      <Button
                        key={i}
                        variant="inline-link"
                        onClick={() =>
                          setSynonyms(synonyms.filter((_, idx) => idx !== i))
                        }
                      >
                        {s} ✕
                      </Button>
                    ))}
                  </SpaceBetween>
                )}
              </SpaceBetween>
            </FormField>
            <FormField
              label={t("Instructions")}
              description={t(
                "Guidance for the AI on when and how to use this metric.",
              )}
            >
              <Textarea
                value={instructions}
                onChange={({ detail }) => setInstructions(detail.value)}
                placeholder={t("Use with order_date as time dimension.")}
                rows={3}
              />
            </FormField>
            <FormField
              label={t("Examples")}
              description={t(
                "Example natural language questions this metric answers.",
              )}
            >
              <AttributeEditor
                items={examples}
                onAddButtonClick={() =>
                  setExamples([...examples, { value: "" }])
                }
                onRemoveButtonClick={({ detail }) => {
                  const updated = [...examples];
                  updated.splice(detail.itemIndex, 1);
                  setExamples(updated);
                }}
                addButtonText={t("Add example")}
                removeButtonText={t("Remove")}
                definition={[
                  {
                    label: t("Question"),
                    control: (item, itemIndex) => (
                      <Input
                        value={item.value}
                        onChange={({ detail }) => {
                          const updated = [...examples];
                          updated[itemIndex] = { value: detail.value };
                          setExamples(updated);
                        }}
                        placeholder={t(
                          "What was the total revenue last month?",
                        )}
                      />
                    ),
                  },
                ]}
              />
            </FormField>
          </SpaceBetween>
        </Container>

        <Container
          header={
            <Header variant="h2">{t("Ontology Links (optional)")}</Header>
          }
        >
          <FormField
            label={t("Ontology classes")}
            description={t(
              "Search for classes from your ontology to link to this metric.",
            )}
            errorText={conceptError}
          >
            <SpaceBetween size="xs">
              <Autosuggest
                value={conceptInput}
                onChange={({ detail }) => setConceptInput(detail.value)}
                onLoadItems={({ detail }) =>
                  handleConceptSearch(detail.filteringText)
                }
                onSelect={({ detail }) => {
                  const uri = detail.value;
                  if (uri && !ontologyConcepts.includes(uri)) {
                    changeConcepts([...ontologyConcepts, uri]);
                  }
                  setConceptInput("");
                }}
                options={conceptOptions}
                statusType={conceptLoading ? "loading" : "finished"}
                placeholder={t("Type to search classes…")}
                empty={t("No classes found")}
                loadingText={t("Searching…")}
                filteringType="manual"
                enteredTextLabel={(value) => t('Use: "{value}"', { value })}
              />
              {ontologyConcepts.length > 0 && (
                <SpaceBetween direction="horizontal" size="xs">
                  {ontologyConcepts.map((c, i) => (
                    <Button
                      key={i}
                      variant="inline-link"
                      onClick={() =>
                        changeConcepts(
                          ontologyConcepts.filter((_, idx) => idx !== i),
                        )
                      }
                    >
                      {c.includes("/") ? c.split("/").pop() : c} ✕
                    </Button>
                  ))}
                </SpaceBetween>
              )}
            </SpaceBetween>
          </FormField>
        </Container>
      </SpaceBetween>
    </Form>
  );
};
