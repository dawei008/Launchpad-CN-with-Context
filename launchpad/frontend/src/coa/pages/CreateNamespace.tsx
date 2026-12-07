// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

import React, { useState } from "react";
import { useNavigate } from "react-router-dom";
import { useBreadcrumbTrail } from "@api-hooks/use-breadcrumb-trail";
import Form from "@cloudscape-design/components/form";
import FormField from "@cloudscape-design/components/form-field";
import Input from "@cloudscape-design/components/input";
import Textarea from "@cloudscape-design/components/textarea";
import Button from "@cloudscape-design/components/button";
import SpaceBetween from "@cloudscape-design/components/space-between";
import Container from "@cloudscape-design/components/container";
import Header from "@cloudscape-design/components/header";
import Alert from "@cloudscape-design/components/alert";
import Box from "@cloudscape-design/components/box";
import Checkbox from "@cloudscape-design/components/checkbox";
import KeyValuePairs from "@cloudscape-design/components/key-value-pairs";
import Modal from "@cloudscape-design/components/modal";
import RadioGroup from "@cloudscape-design/components/radio-group";
import { useCreateNamespace } from "@api-hooks";
import {
  isAgentChannelAbsent,
  useChangeNamespaceAgentAccess,
} from "@api-hooks/use-namespace-agent-access";
import { useUser } from "@auth";
import {
  extractErrorMessage,
  isNamespaceLanguage,
  localizeNamespaceLanguage,
  NAMESPACE_LANGUAGE_OPTIONS,
} from "@utils";
import type { NamespaceLanguage } from "@utils";
import { AccessDeniedError } from "@coa/control-plane-client";
import { useAppI18n } from "../i18n/LocaleProvider";
import { useDataPermission } from "@api-hooks/use-data-permission";
import { ActionNotInRole, ReadingOwnRoles } from "@components/ActionNotInRole";
import { creationRefusalText } from "@utils/creation-refusal";
import {
  generatedIdentifier,
  identifierFromName,
  NAMESPACE_IDENTIFIER_RE,
} from "@utils/namespace-identifier";

/**
 * Creating a namespace. A reader whose roles do not include it is told so in
 * place of the form: the list's button is disabled for them, so they are here
 * by the page's address, and a form would be refused on its last step.
 */
export const CreateNamespace: React.FC = () => {
  const { t } = useAppI18n();
  useBreadcrumbTrail([
    { text: t("Administration") },
    { text: t("Namespaces"), href: "/namespaces" },
    { text: t("Create") },
  ]);
  // Creating a namespace is a platform role's (utils/data-permissions).
  const create = useDataPermission("createNamespace");
  if (create.pending) return <ReadingOwnRoles />;
  if (!create.denied) return <CreateNamespaceForm />;
  return (
    <SpaceBetween size="l">
      <Header variant="h1">{t("Create namespace")}</Header>
      <ActionNotInRole
        header={t("You cannot create a namespace")}
        reason={create.reason ?? ""}
        back={{ href: "/namespaces", text: t("Back to namespaces") }}
      />
    </SpaceBetween>
  );
};

const CreateNamespaceForm: React.FC = () => {
  const navigate = useNavigate();
  const { user } = useUser();
  const { t } = useAppI18n();
  const [displayName, setDisplayName] = useState("");
  const [description, setDescription] = useState("");
  const [language, setLanguage] = useState<NamespaceLanguage>("en");
  const [nameError, setNameError] = useState("");
  // The identifier follows the name until the person writes their own (null:
  // not written). A name that gives none, such as one written only in Chinese,
  // gets the one made up here, once, so it does not change with every keystroke.
  const [ownIdentifier, setOwnIdentifier] = useState<string | null>(null);
  const [madeUpIdentifier] = useState(generatedIdentifier);
  const [identifierError, setIdentifierError] = useState("");
  const [showConfirm, setShowConfirm] = useState(false);
  // Ticked unless the creator clears it: a new namespace is opened to agents
  // by a second, separate request made as the creator. When that request does
  // not succeed the namespace stays closed and the page says so.
  const [openToAgents, setOpenToAgents] = useState(true);
  const [createdNotOpened, setCreatedNotOpened] = useState<string | null>(
    null,
  );
  const agentAccess = useChangeNamespaceAgentAccess();

  const {
    mutate,
    isPending: isCreating,
    error,
  } = useCreateNamespace({
    onSuccess: (output) => {
      const created = output.namespace?.namespaceId;
      if (!openToAgents || !created) {
        navigate("/namespaces");
        return;
      }
      agentAccess.mutate(
        { namespaceId: created, open: true },
        {
          onSuccess: () => navigate("/namespaces"),
          onError: (failure) => {
            // An environment without an agent channel has nothing to open.
            if (isAgentChannelAbsent(failure)) {
              navigate("/namespaces");
              return;
            }
            setShowConfirm(false);
            setCreatedNotOpened(created);
          },
        },
      );
    },
    // Close the confirmation so the form-level error alert is visible.
    onError: () => setShowConfirm(false),
  });

  const isPending = isCreating || agentAccess.isPending;
  const fromName = identifierFromName(displayName);
  const followsName = ownIdentifier === null;
  const madeUp = followsName && !fromName && displayName.trim() !== "";
  const identifier =
    ownIdentifier === null
      ? fromName || (madeUp ? madeUpIdentifier : "")
      : ownIdentifier.trim();
  const refusal = creationRefusalText(error, t);

  const validate = (): boolean => {
    const nameMissing = !displayName.trim();
    // The service's own rule, said here so nothing is sent that it refuses. With
    // no name there is no identifier yet, and the name's error says what to do.
    const identifierRefused =
      !NAMESPACE_IDENTIFIER_RE.test(identifier) &&
      !(nameMissing && followsName);
    setNameError(nameMissing ? t("Namespace name is required.") : "");
    setIdentifierError(
      identifierRefused
        ? t(
            "Enter an identifier of 3 to 64 characters: lowercase letters, digits and hyphens, starting and ending with a letter or digit.",
          )
        : "",
    );
    return !nameMissing && !identifierRefused;
  };

  // The language is immutable once the namespace exists, so creation always
  // goes through a confirmation step that restates the choice.
  const handleSubmit = () => {
    if (!validate()) return;
    setShowConfirm(true);
  };

  const handleConfirm = () => {
    mutate({
      name: identifier,
      displayName: displayName.trim(),
      owner: user?.email ?? "",
      description: description || undefined,
      language,
    });
  };

  if (createdNotOpened) {
    return (
      <Alert
        type="warning"
        header={t("The namespace was created, but it is not open to agents")}
        action={
          <Button onClick={() => navigate(`/namespaces/${createdNotOpened}`)}>
            {t("Go to the namespace")}
          </Button>
        }
      >
        {t(
          "Opening it to agents did not succeed. Open it on the namespace's page.",
        )}
      </Alert>
    );
  }

  return (
    <Form
      actions={
        <SpaceBetween direction="horizontal" size="xs">
          <Button variant="link" onClick={() => navigate("/namespaces")}>
            {t("Cancel")}
          </Button>
          <Button
            variant="primary"
            loading={isPending}
            onClick={handleSubmit}
          >
            {t("Create namespace")}
          </Button>
        </SpaceBetween>
      }
      header={
        <Header
          variant="h1"
          description={t(
            "Create a new namespace to partition your semantic graph into an isolated scope.",
          )}
        >
          {t("Create namespace")}
        </Header>
      }
    >
      {error &&
        (refusal ? (
          // The data service said why, by a code: say it in the reader's language.
          <Alert
            type="warning"
            header={refusal.header}
            data-testid="namespace-create-refused"
          >
            {refusal.text}
          </Alert>
        ) : (
          <Alert
            type="error"
            header={
              error instanceof AccessDeniedError
                ? t("Unauthorized")
                : t("Error creating namespace")
            }
          >
            {extractErrorMessage(error, t("An unexpected error occurred."))}
          </Alert>
        ))}
      <Container
        header={<Header variant="h2">{t("Namespace details")}</Header>}
      >
        <SpaceBetween size="l">
          <FormField
            label={t("Namespace name")}
            description={t(
              "What people see wherever the namespace is listed. It can be changed later.",
            )}
            errorText={nameError}
          >
            <Input
              value={displayName}
              onChange={({ detail }) => {
                setDisplayName(detail.value);
                if (nameError) setNameError("");
              }}
              placeholder={t("e.g., Insurance Prod")}
            />
          </FormField>
          <FormField
            label={t("Identifier")}
            description={
              <>
                {t(
                  "What programs and tools call the namespace. It cannot be changed after the namespace is created.",
                )}
                {madeUp && (
                  <>
                    <br />
                    <span data-testid="namespace-identifier-generated">
                      {t(
                        "The name has no letters or digits to make an identifier from, so this one was generated. You can change it.",
                      )}
                    </span>
                  </>
                )}
              </>
            }
            // The error states the same rule: said once.
            constraintText={
              identifierError
                ? undefined
                : t(
                    "3 to 64 characters: lowercase letters, digits and hyphens, starting and ending with a letter or digit.",
                  )
            }
            errorText={identifierError}
          >
            <Input
              value={ownIdentifier ?? identifier}
              onChange={({ detail }) => {
                // Capitals are never what the service takes; the rest is said on submit.
                setOwnIdentifier(detail.value.toLowerCase());
                if (identifierError) setIdentifierError("");
              }}
              onBlur={() => {
                // Left empty: follow the name again.
                if (ownIdentifier !== null && !ownIdentifier.trim()) {
                  setOwnIdentifier(null);
                }
              }}
              spellcheck={false}
              autoComplete={false}
            />
          </FormField>
          <FormField
            label={<>{t("Description - optional")}</>}
            description={t("A brief description of the namespace purpose.")}
          >
            <Textarea
              value={description}
              onChange={({ detail }) => setDescription(detail.value)}
              placeholder={t(
                "e.g., Production namespace for insurance domain data",
              )}
            />
          </FormField>
          <FormField
            label={t("Language")}
            description={t(
              "Text COA generates (descriptions, synonyms, and labels for document sources) uses this language. Source text and table and column names are kept as-is.",
            )}
            constraintText={t(
              "The language cannot be changed after the namespace is created, and it must match the language of the sources you connect. To use a different language, create a new namespace.",
            )}
          >
            <RadioGroup
              value={language}
              onChange={({ detail }) => {
                if (isNamespaceLanguage(detail.value)) {
                  setLanguage(detail.value);
                }
              }}
              items={NAMESPACE_LANGUAGE_OPTIONS.map((option) => ({
                value: option.value,
                label: t(option.label),
              }))}
            />
          </FormField>
          <FormField label={t("Agent access")}>
            <Checkbox
              checked={openToAgents}
              onChange={({ detail }) => setOpenToAgents(detail.checked)}
              description={t(
                "People who may view this namespace can query it through an agent once it has data. Clear the box to keep it closed. Either way it can be changed later on the namespace's page.",
              )}
            >
              {t("Open to agents on creation")}
            </Checkbox>
          </FormField>
        </SpaceBetween>
      </Container>
      {showConfirm && (
        <Modal
          visible={showConfirm}
          onDismiss={() => {
            // Keep the confirmation open while the create request is in flight.
            if (!isPending) setShowConfirm(false);
          }}
          header={t("Confirm namespace language")}
          footer={
            <Box float="right">
              <SpaceBetween direction="horizontal" size="xs">
                <Button
                  variant="link"
                  disabled={isPending}
                  onClick={() => setShowConfirm(false)}
                >
                  {t("Back")}
                </Button>
                <Button
                  variant="primary"
                  loading={isPending}
                  onClick={handleConfirm}
                >
                  {t("Confirm and create")}
                </Button>
              </SpaceBetween>
            </Box>
          }
        >
          <SpaceBetween size="m">
            <KeyValuePairs
              columns={2}
              items={[
                { label: t("Namespace name"), value: displayName.trim() },
                { label: t("Identifier"), value: identifier },
                {
                  label: t("Language"),
                  value: localizeNamespaceLanguage(language, t),
                },
                {
                  label: t("Agent access"),
                  value: openToAgents
                    ? t("Opened once created")
                    : t("Not open to agents"),
                },
              ]}
            />
            <Alert type="warning" header={t("The language cannot be changed")}>
              <b>{localizeNamespaceLanguage(language, t)}</b>:{" "}
              {t(
                "This namespace will be created in this language. The language cannot be changed later, and it must match the language of the sources you connect. To use a different language, you must create a new namespace.",
              )}
            </Alert>
          </SpaceBetween>
        </Modal>
      )}
    </Form>
  );
};
