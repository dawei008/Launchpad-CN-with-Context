import { type HostHeaderInputConfig, type HostHeaderResolvedConfig } from "@aws-sdk/middleware-host-header";
import { type UserAgentInputConfig, type UserAgentResolvedConfig } from "@aws-sdk/middleware-user-agent";
import { type EndpointInputConfig, type EndpointRequiredInputConfig, type EndpointRequiredResolvedConfig, type EndpointResolvedConfig } from "@smithy/middleware-endpoint";
import { type RetryInputConfig, type RetryResolvedConfig } from "@smithy/middleware-retry";
import type { HttpHandlerUserInput as __HttpHandlerUserInput } from "@smithy/protocol-http";
import { type DefaultsMode as __DefaultsMode, type SmithyConfiguration as __SmithyConfiguration, type SmithyResolvedConfiguration as __SmithyResolvedConfiguration, Client as __Client } from "@smithy/smithy-client";
import type { BodyLengthCalculator as __BodyLengthCalculator, CheckOptionalClientConfig as __CheckOptionalClientConfig, ChecksumConstructor as __ChecksumConstructor, Decoder as __Decoder, Encoder as __Encoder, HashConstructor as __HashConstructor, HttpHandlerOptions as __HttpHandlerOptions, Logger as __Logger, Provider as __Provider, StreamCollector as __StreamCollector, UrlParser as __UrlParser, UserAgent as __UserAgent } from "@smithy/types";
import { type HttpAuthSchemeInputConfig, type HttpAuthSchemeResolvedConfig } from "./auth/httpAuthSchemeProvider";
import type { AcceptProposalCommandInput, AcceptProposalCommandOutput } from "./commands/AcceptProposalCommand";
import type { ApproveSourceCommandInput, ApproveSourceCommandOutput } from "./commands/ApproveSourceCommand";
import type { BulkDeleteMetricsCommandInput, BulkDeleteMetricsCommandOutput } from "./commands/BulkDeleteMetricsCommand";
import type { CancelProposalCommandInput, CancelProposalCommandOutput } from "./commands/CancelProposalCommand";
import type { CloseNamespaceToAgentsCommandInput, CloseNamespaceToAgentsCommandOutput } from "./commands/CloseNamespaceToAgentsCommand";
import type { CompileConstraintsCommandInput, CompileConstraintsCommandOutput } from "./commands/CompileConstraintsCommand";
import type { CreateGrantCommandInput, CreateGrantCommandOutput } from "./commands/CreateGrantCommand";
import type { CreateMetricCommandInput, CreateMetricCommandOutput } from "./commands/CreateMetricCommand";
import type { CreateNamespaceCommandInput, CreateNamespaceCommandOutput } from "./commands/CreateNamespaceCommand";
import type { CreatePlatformGrantCommandInput, CreatePlatformGrantCommandOutput } from "./commands/CreatePlatformGrantCommand";
import type { CreateSourceCommandInput, CreateSourceCommandOutput } from "./commands/CreateSourceCommand";
import type { DeleteGrantCommandInput, DeleteGrantCommandOutput } from "./commands/DeleteGrantCommand";
import type { DeleteMetricCommandInput, DeleteMetricCommandOutput } from "./commands/DeleteMetricCommand";
import type { DeleteNamespaceCommandInput, DeleteNamespaceCommandOutput } from "./commands/DeleteNamespaceCommand";
import type { DeleteOntologyCommandInput, DeleteOntologyCommandOutput } from "./commands/DeleteOntologyCommand";
import type { DeletePlatformGrantCommandInput, DeletePlatformGrantCommandOutput } from "./commands/DeletePlatformGrantCommand";
import type { DeleteSourceCommandInput, DeleteSourceCommandOutput } from "./commands/DeleteSourceCommand";
import type { DownloadOntologyCommandInput, DownloadOntologyCommandOutput } from "./commands/DownloadOntologyCommand";
import type { ExportOsiCommandInput, ExportOsiCommandOutput } from "./commands/ExportOsiCommand";
import type { GetGraphClassCommandInput, GetGraphClassCommandOutput } from "./commands/GetGraphClassCommand";
import type { GetGraphDatatypePropertyCommandInput, GetGraphDatatypePropertyCommandOutput } from "./commands/GetGraphDatatypePropertyCommand";
import type { GetGraphObjectPropertyCommandInput, GetGraphObjectPropertyCommandOutput } from "./commands/GetGraphObjectPropertyCommand";
import type { GetImportJobCommandInput, GetImportJobCommandOutput } from "./commands/GetImportJobCommand";
import type { GetInductionJobCommandInput, GetInductionJobCommandOutput } from "./commands/GetInductionJobCommand";
import type { GetInferConstraintsJobCommandInput, GetInferConstraintsJobCommandOutput } from "./commands/GetInferConstraintsJobCommand";
import type { GetIngestStatusCommandInput, GetIngestStatusCommandOutput } from "./commands/GetIngestStatusCommand";
import type { GetMetricCommandInput, GetMetricCommandOutput } from "./commands/GetMetricCommand";
import type { GetNamespaceAgentAccessCommandInput, GetNamespaceAgentAccessCommandOutput } from "./commands/GetNamespaceAgentAccessCommand";
import type { GetNamespaceCommandInput, GetNamespaceCommandOutput } from "./commands/GetNamespaceCommand";
import type { GetNamespaceRoleCommandInput, GetNamespaceRoleCommandOutput } from "./commands/GetNamespaceRoleCommand";
import type { GetOntologyCommandInput, GetOntologyCommandOutput } from "./commands/GetOntologyCommand";
import type { GetOntologyOverviewCommandInput, GetOntologyOverviewCommandOutput } from "./commands/GetOntologyOverviewCommand";
import type { GetOntologyUploadUrlCommandInput, GetOntologyUploadUrlCommandOutput } from "./commands/GetOntologyUploadUrlCommand";
import type { GetOsiUploadUrlCommandInput, GetOsiUploadUrlCommandOutput } from "./commands/GetOsiUploadUrlCommand";
import type { GetProposalCommandInput, GetProposalCommandOutput } from "./commands/GetProposalCommand";
import type { GetProposalUploadUrlsCommandInput, GetProposalUploadUrlsCommandOutput } from "./commands/GetProposalUploadUrlsCommand";
import type { GetProposalValidationJobCommandInput, GetProposalValidationJobCommandOutput } from "./commands/GetProposalValidationJobCommand";
import type { GetSourceCommandInput, GetSourceCommandOutput } from "./commands/GetSourceCommand";
import type { GetSourceScanJobCommandInput, GetSourceScanJobCommandOutput } from "./commands/GetSourceScanJobCommand";
import type { GetSourceTableCommandInput, GetSourceTableCommandOutput } from "./commands/GetSourceTableCommand";
import type { GetSourceUploadUrlsCommandInput, GetSourceUploadUrlsCommandOutput } from "./commands/GetSourceUploadUrlsCommand";
import type { GetSystemHealthCommandInput, GetSystemHealthCommandOutput } from "./commands/GetSystemHealthCommand";
import type { GraphSearchCommandInput, GraphSearchCommandOutput } from "./commands/GraphSearchCommand";
import type { HealthCheckCommandInput, HealthCheckCommandOutput } from "./commands/HealthCheckCommand";
import type { ImportOsiCommandInput, ImportOsiCommandOutput } from "./commands/ImportOsiCommand";
import type { InferConstraintsCommandInput, InferConstraintsCommandOutput } from "./commands/InferConstraintsCommand";
import type { IngestOntologyFromS3CommandInput, IngestOntologyFromS3CommandOutput } from "./commands/IngestOntologyFromS3Command";
import type { KeepRescanRemovalCommandInput, KeepRescanRemovalCommandOutput } from "./commands/KeepRescanRemovalCommand";
import type { ListFoundationalOntologiesCommandInput, ListFoundationalOntologiesCommandOutput } from "./commands/ListFoundationalOntologiesCommand";
import type { ListInducedDatasourcesCommandInput, ListInducedDatasourcesCommandOutput } from "./commands/ListInducedDatasourcesCommand";
import type { ListMetricsCommandInput, ListMetricsCommandOutput } from "./commands/ListMetricsCommand";
import type { ListNamespaceGrantsCommandInput, ListNamespaceGrantsCommandOutput } from "./commands/ListNamespaceGrantsCommand";
import type { ListNamespaceRolesCommandInput, ListNamespaceRolesCommandOutput } from "./commands/ListNamespaceRolesCommand";
import type { ListNamespacesCommandInput, ListNamespacesCommandOutput } from "./commands/ListNamespacesCommand";
import type { ListOntologiesCommandInput, ListOntologiesCommandOutput } from "./commands/ListOntologiesCommand";
import type { ListPlatformGrantsCommandInput, ListPlatformGrantsCommandOutput } from "./commands/ListPlatformGrantsCommand";
import type { ListPlatformRolesCommandInput, ListPlatformRolesCommandOutput } from "./commands/ListPlatformRolesCommand";
import type { ListPrincipalGrantsCommandInput, ListPrincipalGrantsCommandOutput } from "./commands/ListPrincipalGrantsCommand";
import type { ListProposalsCommandInput, ListProposalsCommandOutput } from "./commands/ListProposalsCommand";
import type { ListSourceScanJobsCommandInput, ListSourceScanJobsCommandOutput } from "./commands/ListSourceScanJobsCommand";
import type { ListSourcesCommandInput, ListSourcesCommandOutput } from "./commands/ListSourcesCommand";
import type { ListSourceTablesCommandInput, ListSourceTablesCommandOutput } from "./commands/ListSourceTablesCommand";
import type { LoadFoundationalOntologyCommandInput, LoadFoundationalOntologyCommandOutput } from "./commands/LoadFoundationalOntologyCommand";
import type { OpenNamespaceToAgentsCommandInput, OpenNamespaceToAgentsCommandOutput } from "./commands/OpenNamespaceToAgentsCommand";
import type { PutSourceEventRescanCommandInput, PutSourceEventRescanCommandOutput } from "./commands/PutSourceEventRescanCommand";
import type { PutSourceRescanScheduleCommandInput, PutSourceRescanScheduleCommandOutput } from "./commands/PutSourceRescanScheduleCommand";
import type { RejectProposalsCommandInput, RejectProposalsCommandOutput } from "./commands/RejectProposalsCommand";
import type { RejectSourceCommandInput, RejectSourceCommandOutput } from "./commands/RejectSourceCommand";
import type { RepairProposalDatatypesCommandInput, RepairProposalDatatypesCommandOutput } from "./commands/RepairProposalDatatypesCommand";
import type { RescanSourceCommandInput, RescanSourceCommandOutput } from "./commands/RescanSourceCommand";
import type { ReviewSourceColumnCommandInput, ReviewSourceColumnCommandOutput } from "./commands/ReviewSourceColumnCommand";
import type { ReviewSourceTableCommandInput, ReviewSourceTableCommandOutput } from "./commands/ReviewSourceTableCommand";
import type { StartInductionCommandInput, StartInductionCommandOutput } from "./commands/StartInductionCommand";
import type { UpdateMetricCommandInput, UpdateMetricCommandOutput } from "./commands/UpdateMetricCommand";
import type { UpdateNamespaceCommandInput, UpdateNamespaceCommandOutput } from "./commands/UpdateNamespaceCommand";
import type { UpdateNamespaceStatusCommandInput, UpdateNamespaceStatusCommandOutput } from "./commands/UpdateNamespaceStatusCommand";
import type { UpdateProposalCommandInput, UpdateProposalCommandOutput } from "./commands/UpdateProposalCommand";
import type { UpdateSourceColumnMetadataCommandInput, UpdateSourceColumnMetadataCommandOutput } from "./commands/UpdateSourceColumnMetadataCommand";
import type { UpdateSourceMetadataCommandInput, UpdateSourceMetadataCommandOutput } from "./commands/UpdateSourceMetadataCommand";
import type { UpdateSourceTableKeysCommandInput, UpdateSourceTableKeysCommandOutput } from "./commands/UpdateSourceTableKeysCommand";
import type { UpdateSourceTableMetadataCommandInput, UpdateSourceTableMetadataCommandOutput } from "./commands/UpdateSourceTableMetadataCommand";
import type { ValidateProposalCommandInput, ValidateProposalCommandOutput } from "./commands/ValidateProposalCommand";
import { type ClientInputEndpointParameters, type ClientResolvedEndpointParameters, type EndpointParameters } from "./endpoint/EndpointParameters";
import { type RuntimeExtension, type RuntimeExtensionsConfig } from "./runtimeExtensions";
export { __Client };
/**
 * @public
 */
export type ServiceInputTypes = AcceptProposalCommandInput | ApproveSourceCommandInput | BulkDeleteMetricsCommandInput | CancelProposalCommandInput | CloseNamespaceToAgentsCommandInput | CompileConstraintsCommandInput | CreateGrantCommandInput | CreateMetricCommandInput | CreateNamespaceCommandInput | CreatePlatformGrantCommandInput | CreateSourceCommandInput | DeleteGrantCommandInput | DeleteMetricCommandInput | DeleteNamespaceCommandInput | DeleteOntologyCommandInput | DeletePlatformGrantCommandInput | DeleteSourceCommandInput | DownloadOntologyCommandInput | ExportOsiCommandInput | GetGraphClassCommandInput | GetGraphDatatypePropertyCommandInput | GetGraphObjectPropertyCommandInput | GetImportJobCommandInput | GetInductionJobCommandInput | GetInferConstraintsJobCommandInput | GetIngestStatusCommandInput | GetMetricCommandInput | GetNamespaceAgentAccessCommandInput | GetNamespaceCommandInput | GetNamespaceRoleCommandInput | GetOntologyCommandInput | GetOntologyOverviewCommandInput | GetOntologyUploadUrlCommandInput | GetOsiUploadUrlCommandInput | GetProposalCommandInput | GetProposalUploadUrlsCommandInput | GetProposalValidationJobCommandInput | GetSourceCommandInput | GetSourceScanJobCommandInput | GetSourceTableCommandInput | GetSourceUploadUrlsCommandInput | GetSystemHealthCommandInput | GraphSearchCommandInput | HealthCheckCommandInput | ImportOsiCommandInput | InferConstraintsCommandInput | IngestOntologyFromS3CommandInput | KeepRescanRemovalCommandInput | ListFoundationalOntologiesCommandInput | ListInducedDatasourcesCommandInput | ListMetricsCommandInput | ListNamespaceGrantsCommandInput | ListNamespaceRolesCommandInput | ListNamespacesCommandInput | ListOntologiesCommandInput | ListPlatformGrantsCommandInput | ListPlatformRolesCommandInput | ListPrincipalGrantsCommandInput | ListProposalsCommandInput | ListSourceScanJobsCommandInput | ListSourceTablesCommandInput | ListSourcesCommandInput | LoadFoundationalOntologyCommandInput | OpenNamespaceToAgentsCommandInput | PutSourceEventRescanCommandInput | PutSourceRescanScheduleCommandInput | RejectProposalsCommandInput | RejectSourceCommandInput | RepairProposalDatatypesCommandInput | RescanSourceCommandInput | ReviewSourceColumnCommandInput | ReviewSourceTableCommandInput | StartInductionCommandInput | UpdateMetricCommandInput | UpdateNamespaceCommandInput | UpdateNamespaceStatusCommandInput | UpdateProposalCommandInput | UpdateSourceColumnMetadataCommandInput | UpdateSourceMetadataCommandInput | UpdateSourceTableKeysCommandInput | UpdateSourceTableMetadataCommandInput | ValidateProposalCommandInput;
/**
 * @public
 */
export type ServiceOutputTypes = AcceptProposalCommandOutput | ApproveSourceCommandOutput | BulkDeleteMetricsCommandOutput | CancelProposalCommandOutput | CloseNamespaceToAgentsCommandOutput | CompileConstraintsCommandOutput | CreateGrantCommandOutput | CreateMetricCommandOutput | CreateNamespaceCommandOutput | CreatePlatformGrantCommandOutput | CreateSourceCommandOutput | DeleteGrantCommandOutput | DeleteMetricCommandOutput | DeleteNamespaceCommandOutput | DeleteOntologyCommandOutput | DeletePlatformGrantCommandOutput | DeleteSourceCommandOutput | DownloadOntologyCommandOutput | ExportOsiCommandOutput | GetGraphClassCommandOutput | GetGraphDatatypePropertyCommandOutput | GetGraphObjectPropertyCommandOutput | GetImportJobCommandOutput | GetInductionJobCommandOutput | GetInferConstraintsJobCommandOutput | GetIngestStatusCommandOutput | GetMetricCommandOutput | GetNamespaceAgentAccessCommandOutput | GetNamespaceCommandOutput | GetNamespaceRoleCommandOutput | GetOntologyCommandOutput | GetOntologyOverviewCommandOutput | GetOntologyUploadUrlCommandOutput | GetOsiUploadUrlCommandOutput | GetProposalCommandOutput | GetProposalUploadUrlsCommandOutput | GetProposalValidationJobCommandOutput | GetSourceCommandOutput | GetSourceScanJobCommandOutput | GetSourceTableCommandOutput | GetSourceUploadUrlsCommandOutput | GetSystemHealthCommandOutput | GraphSearchCommandOutput | HealthCheckCommandOutput | ImportOsiCommandOutput | InferConstraintsCommandOutput | IngestOntologyFromS3CommandOutput | KeepRescanRemovalCommandOutput | ListFoundationalOntologiesCommandOutput | ListInducedDatasourcesCommandOutput | ListMetricsCommandOutput | ListNamespaceGrantsCommandOutput | ListNamespaceRolesCommandOutput | ListNamespacesCommandOutput | ListOntologiesCommandOutput | ListPlatformGrantsCommandOutput | ListPlatformRolesCommandOutput | ListPrincipalGrantsCommandOutput | ListProposalsCommandOutput | ListSourceScanJobsCommandOutput | ListSourceTablesCommandOutput | ListSourcesCommandOutput | LoadFoundationalOntologyCommandOutput | OpenNamespaceToAgentsCommandOutput | PutSourceEventRescanCommandOutput | PutSourceRescanScheduleCommandOutput | RejectProposalsCommandOutput | RejectSourceCommandOutput | RepairProposalDatatypesCommandOutput | RescanSourceCommandOutput | ReviewSourceColumnCommandOutput | ReviewSourceTableCommandOutput | StartInductionCommandOutput | UpdateMetricCommandOutput | UpdateNamespaceCommandOutput | UpdateNamespaceStatusCommandOutput | UpdateProposalCommandOutput | UpdateSourceColumnMetadataCommandOutput | UpdateSourceMetadataCommandOutput | UpdateSourceTableKeysCommandOutput | UpdateSourceTableMetadataCommandOutput | ValidateProposalCommandOutput;
/**
 * @public
 */
export interface ClientDefaults extends Partial<__SmithyConfiguration<__HttpHandlerOptions>> {
    /**
     * The HTTP handler to use or its constructor options. Fetch in browser and Https in Nodejs.
     */
    requestHandler?: __HttpHandlerUserInput;
    /**
     * A constructor for a class implementing the {@link @smithy/types#ChecksumConstructor} interface
     * that computes the SHA-256 HMAC or checksum of a string or binary buffer.
     * @internal
     */
    sha256?: __ChecksumConstructor | __HashConstructor;
    /**
     * The function that will be used to convert strings into HTTP endpoints.
     * @internal
     */
    urlParser?: __UrlParser;
    /**
     * A function that can calculate the length of a request body.
     * @internal
     */
    bodyLengthChecker?: __BodyLengthCalculator;
    /**
     * A function that converts a stream into an array of bytes.
     * @internal
     */
    streamCollector?: __StreamCollector;
    /**
     * The function that will be used to convert a base64-encoded string to a byte array.
     * @internal
     */
    base64Decoder?: __Decoder;
    /**
     * The function that will be used to convert binary data to a base64-encoded string.
     * @internal
     */
    base64Encoder?: __Encoder;
    /**
     * The function that will be used to convert a UTF8-encoded string to a byte array.
     * @internal
     */
    utf8Decoder?: __Decoder;
    /**
     * The function that will be used to convert binary data to a UTF-8 encoded string.
     * @internal
     */
    utf8Encoder?: __Encoder;
    /**
     * The runtime environment.
     * @internal
     */
    runtime?: string;
    /**
     * Disable dynamically changing the endpoint of the client based on the hostPrefix
     * trait of an operation.
     */
    disableHostPrefix?: boolean;
    /**
     * Setting a client profile is similar to setting a value for the
     * AWS_PROFILE environment variable. Setting a profile on a client
     * in code only affects the single client instance, unlike AWS_PROFILE.
     *
     * When set, and only for environments where an AWS configuration
     * file exists, fields configurable by this file will be retrieved
     * from the specified profile within that file.
     * Conflicting code configuration and environment variables will
     * still have higher priority.
     *
     * For client credential resolution that involves checking the AWS
     * configuration file, the client's profile (this value) will be
     * used unless a different profile is set in the credential
     * provider options.
     *
     */
    profile?: string;
    /**
     * The provider populating default tracking information to be sent with `user-agent`, `x-amz-user-agent` header
     * @internal
     */
    defaultUserAgentProvider?: __Provider<__UserAgent>;
    /**
     * Value for how many times a request will be made at most in case of retry.
     */
    maxAttempts?: number | __Provider<number>;
    /**
     * Specifies which retry algorithm to use.
     * @see https://docs.aws.amazon.com/AWSJavaScriptSDK/v3/latest/Package/-smithy-util-retry/Enum/RETRY_MODES/
     *
     */
    retryMode?: string | __Provider<string>;
    /**
     * Optional logger for logging debug/info/warn/error.
     */
    logger?: __Logger;
    /**
     * Optional extensions
     */
    extensions?: RuntimeExtension[];
    /**
     * The {@link @smithy/smithy-client#DefaultsMode} that will be used to determine how certain default configuration options are resolved in the SDK.
     */
    defaultsMode?: __DefaultsMode | __Provider<__DefaultsMode>;
}
/**
 * @public
 */
export type ControlPlaneServiceClientConfigType = Partial<__SmithyConfiguration<__HttpHandlerOptions>> & ClientDefaults & UserAgentInputConfig & RetryInputConfig & HostHeaderInputConfig & EndpointInputConfig<EndpointParameters> & EndpointRequiredInputConfig & HttpAuthSchemeInputConfig & ClientInputEndpointParameters;
/**
 * @public
 *
 *  The configuration interface of ControlPlaneServiceClient class constructor that set the region, credentials and other options.
 */
export interface ControlPlaneServiceClientConfig extends ControlPlaneServiceClientConfigType {
}
/**
 * @public
 */
export type ControlPlaneServiceClientResolvedConfigType = __SmithyResolvedConfiguration<__HttpHandlerOptions> & Required<ClientDefaults> & RuntimeExtensionsConfig & UserAgentResolvedConfig & RetryResolvedConfig & HostHeaderResolvedConfig & EndpointResolvedConfig<EndpointParameters> & EndpointRequiredResolvedConfig & HttpAuthSchemeResolvedConfig & ClientResolvedEndpointParameters;
/**
 * @public
 *
 *  The resolved configuration interface of ControlPlaneServiceClient class. This is resolved and normalized from the {@link ControlPlaneServiceClientConfig | constructor configuration interface}.
 */
export interface ControlPlaneServiceClientResolvedConfig extends ControlPlaneServiceClientResolvedConfigType {
}
/**
 * @public
 */
export declare class ControlPlaneServiceClient extends __Client<__HttpHandlerOptions, ServiceInputTypes, ServiceOutputTypes, ControlPlaneServiceClientResolvedConfig> {
    /**
     * The resolved configuration of ControlPlaneServiceClient class. This is resolved and normalized from the {@link ControlPlaneServiceClientConfig | constructor configuration interface}.
     */
    readonly config: ControlPlaneServiceClientResolvedConfig;
    constructor(...[configuration]: __CheckOptionalClientConfig<ControlPlaneServiceClientConfig>);
    /**
     * Destroy underlying resources, like sockets. It's usually not necessary to do this.
     * However in Node.js, it's best to explicitly shut down the client's agent when it is no longer needed.
     * Otherwise, sockets might stay open for quite a long time before the server terminates them.
     */
    destroy(): void;
}
