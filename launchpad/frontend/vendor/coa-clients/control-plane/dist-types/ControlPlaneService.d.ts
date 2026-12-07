import type { HttpHandlerOptions as __HttpHandlerOptions, PaginationConfiguration, Paginator } from "@smithy/types";
import { type AcceptProposalCommandInput, type AcceptProposalCommandOutput } from "./commands/AcceptProposalCommand";
import { type ApproveSourceCommandInput, type ApproveSourceCommandOutput } from "./commands/ApproveSourceCommand";
import { type BulkDeleteMetricsCommandInput, type BulkDeleteMetricsCommandOutput } from "./commands/BulkDeleteMetricsCommand";
import { type CancelProposalCommandInput, type CancelProposalCommandOutput } from "./commands/CancelProposalCommand";
import { type CloseNamespaceToAgentsCommandInput, type CloseNamespaceToAgentsCommandOutput } from "./commands/CloseNamespaceToAgentsCommand";
import { type CompileConstraintsCommandInput, type CompileConstraintsCommandOutput } from "./commands/CompileConstraintsCommand";
import { type CreateGrantCommandInput, type CreateGrantCommandOutput } from "./commands/CreateGrantCommand";
import { type CreateMetricCommandInput, type CreateMetricCommandOutput } from "./commands/CreateMetricCommand";
import { type CreateNamespaceCommandInput, type CreateNamespaceCommandOutput } from "./commands/CreateNamespaceCommand";
import { type CreatePlatformGrantCommandInput, type CreatePlatformGrantCommandOutput } from "./commands/CreatePlatformGrantCommand";
import { type CreateSourceCommandInput, type CreateSourceCommandOutput } from "./commands/CreateSourceCommand";
import { type DeleteGrantCommandInput, type DeleteGrantCommandOutput } from "./commands/DeleteGrantCommand";
import { type DeleteMetricCommandInput, type DeleteMetricCommandOutput } from "./commands/DeleteMetricCommand";
import { type DeleteNamespaceCommandInput, type DeleteNamespaceCommandOutput } from "./commands/DeleteNamespaceCommand";
import { type DeleteOntologyCommandInput, type DeleteOntologyCommandOutput } from "./commands/DeleteOntologyCommand";
import { type DeletePlatformGrantCommandInput, type DeletePlatformGrantCommandOutput } from "./commands/DeletePlatformGrantCommand";
import { type DeleteSourceCommandInput, type DeleteSourceCommandOutput } from "./commands/DeleteSourceCommand";
import { type DownloadOntologyCommandInput, type DownloadOntologyCommandOutput } from "./commands/DownloadOntologyCommand";
import { type ExportOsiCommandInput, type ExportOsiCommandOutput } from "./commands/ExportOsiCommand";
import { type GetGraphClassCommandInput, type GetGraphClassCommandOutput } from "./commands/GetGraphClassCommand";
import { type GetGraphDatatypePropertyCommandInput, type GetGraphDatatypePropertyCommandOutput } from "./commands/GetGraphDatatypePropertyCommand";
import { type GetGraphObjectPropertyCommandInput, type GetGraphObjectPropertyCommandOutput } from "./commands/GetGraphObjectPropertyCommand";
import { type GetImportJobCommandInput, type GetImportJobCommandOutput } from "./commands/GetImportJobCommand";
import { type GetInductionJobCommandInput, type GetInductionJobCommandOutput } from "./commands/GetInductionJobCommand";
import { type GetInferConstraintsJobCommandInput, type GetInferConstraintsJobCommandOutput } from "./commands/GetInferConstraintsJobCommand";
import { type GetIngestStatusCommandInput, type GetIngestStatusCommandOutput } from "./commands/GetIngestStatusCommand";
import { type GetMetricCommandInput, type GetMetricCommandOutput } from "./commands/GetMetricCommand";
import { type GetNamespaceAgentAccessCommandInput, type GetNamespaceAgentAccessCommandOutput } from "./commands/GetNamespaceAgentAccessCommand";
import { type GetNamespaceCommandInput, type GetNamespaceCommandOutput } from "./commands/GetNamespaceCommand";
import { type GetNamespaceRoleCommandInput, type GetNamespaceRoleCommandOutput } from "./commands/GetNamespaceRoleCommand";
import { type GetOntologyCommandInput, type GetOntologyCommandOutput } from "./commands/GetOntologyCommand";
import { type GetOntologyOverviewCommandInput, type GetOntologyOverviewCommandOutput } from "./commands/GetOntologyOverviewCommand";
import { type GetOntologyUploadUrlCommandInput, type GetOntologyUploadUrlCommandOutput } from "./commands/GetOntologyUploadUrlCommand";
import { type GetOsiUploadUrlCommandInput, type GetOsiUploadUrlCommandOutput } from "./commands/GetOsiUploadUrlCommand";
import { type GetProposalCommandInput, type GetProposalCommandOutput } from "./commands/GetProposalCommand";
import { type GetProposalUploadUrlsCommandInput, type GetProposalUploadUrlsCommandOutput } from "./commands/GetProposalUploadUrlsCommand";
import { type GetProposalValidationJobCommandInput, type GetProposalValidationJobCommandOutput } from "./commands/GetProposalValidationJobCommand";
import { type GetSourceCommandInput, type GetSourceCommandOutput } from "./commands/GetSourceCommand";
import { type GetSourceScanJobCommandInput, type GetSourceScanJobCommandOutput } from "./commands/GetSourceScanJobCommand";
import { type GetSourceTableCommandInput, type GetSourceTableCommandOutput } from "./commands/GetSourceTableCommand";
import { type GetSourceUploadUrlsCommandInput, type GetSourceUploadUrlsCommandOutput } from "./commands/GetSourceUploadUrlsCommand";
import { type GetSystemHealthCommandInput, type GetSystemHealthCommandOutput } from "./commands/GetSystemHealthCommand";
import { type GraphSearchCommandInput, type GraphSearchCommandOutput } from "./commands/GraphSearchCommand";
import { type HealthCheckCommandInput, type HealthCheckCommandOutput } from "./commands/HealthCheckCommand";
import { type ImportOsiCommandInput, type ImportOsiCommandOutput } from "./commands/ImportOsiCommand";
import { type InferConstraintsCommandInput, type InferConstraintsCommandOutput } from "./commands/InferConstraintsCommand";
import { type IngestOntologyFromS3CommandInput, type IngestOntologyFromS3CommandOutput } from "./commands/IngestOntologyFromS3Command";
import { type KeepRescanRemovalCommandInput, type KeepRescanRemovalCommandOutput } from "./commands/KeepRescanRemovalCommand";
import { type ListFoundationalOntologiesCommandInput, type ListFoundationalOntologiesCommandOutput } from "./commands/ListFoundationalOntologiesCommand";
import { type ListInducedDatasourcesCommandInput, type ListInducedDatasourcesCommandOutput } from "./commands/ListInducedDatasourcesCommand";
import { type ListMetricsCommandInput, type ListMetricsCommandOutput } from "./commands/ListMetricsCommand";
import { type ListNamespaceGrantsCommandInput, type ListNamespaceGrantsCommandOutput } from "./commands/ListNamespaceGrantsCommand";
import { type ListNamespaceRolesCommandInput, type ListNamespaceRolesCommandOutput } from "./commands/ListNamespaceRolesCommand";
import { type ListNamespacesCommandInput, type ListNamespacesCommandOutput } from "./commands/ListNamespacesCommand";
import { type ListOntologiesCommandInput, type ListOntologiesCommandOutput } from "./commands/ListOntologiesCommand";
import { type ListPlatformGrantsCommandInput, type ListPlatformGrantsCommandOutput } from "./commands/ListPlatformGrantsCommand";
import { type ListPlatformRolesCommandInput, type ListPlatformRolesCommandOutput } from "./commands/ListPlatformRolesCommand";
import { type ListPrincipalGrantsCommandInput, type ListPrincipalGrantsCommandOutput } from "./commands/ListPrincipalGrantsCommand";
import { type ListProposalsCommandInput, type ListProposalsCommandOutput } from "./commands/ListProposalsCommand";
import { type ListSourceScanJobsCommandInput, type ListSourceScanJobsCommandOutput } from "./commands/ListSourceScanJobsCommand";
import { type ListSourcesCommandInput, type ListSourcesCommandOutput } from "./commands/ListSourcesCommand";
import { type ListSourceTablesCommandInput, type ListSourceTablesCommandOutput } from "./commands/ListSourceTablesCommand";
import { type LoadFoundationalOntologyCommandInput, type LoadFoundationalOntologyCommandOutput } from "./commands/LoadFoundationalOntologyCommand";
import { type OpenNamespaceToAgentsCommandInput, type OpenNamespaceToAgentsCommandOutput } from "./commands/OpenNamespaceToAgentsCommand";
import { type PutSourceEventRescanCommandInput, type PutSourceEventRescanCommandOutput } from "./commands/PutSourceEventRescanCommand";
import { type PutSourceRescanScheduleCommandInput, type PutSourceRescanScheduleCommandOutput } from "./commands/PutSourceRescanScheduleCommand";
import { type RejectProposalsCommandInput, type RejectProposalsCommandOutput } from "./commands/RejectProposalsCommand";
import { type RejectSourceCommandInput, type RejectSourceCommandOutput } from "./commands/RejectSourceCommand";
import { type RepairProposalDatatypesCommandInput, type RepairProposalDatatypesCommandOutput } from "./commands/RepairProposalDatatypesCommand";
import { type RescanSourceCommandInput, type RescanSourceCommandOutput } from "./commands/RescanSourceCommand";
import { type ReviewSourceColumnCommandInput, type ReviewSourceColumnCommandOutput } from "./commands/ReviewSourceColumnCommand";
import { type ReviewSourceTableCommandInput, type ReviewSourceTableCommandOutput } from "./commands/ReviewSourceTableCommand";
import { type StartInductionCommandInput, type StartInductionCommandOutput } from "./commands/StartInductionCommand";
import { type UpdateMetricCommandInput, type UpdateMetricCommandOutput } from "./commands/UpdateMetricCommand";
import { type UpdateNamespaceCommandInput, type UpdateNamespaceCommandOutput } from "./commands/UpdateNamespaceCommand";
import { type UpdateNamespaceStatusCommandInput, type UpdateNamespaceStatusCommandOutput } from "./commands/UpdateNamespaceStatusCommand";
import { type UpdateProposalCommandInput, type UpdateProposalCommandOutput } from "./commands/UpdateProposalCommand";
import { type UpdateSourceColumnMetadataCommandInput, type UpdateSourceColumnMetadataCommandOutput } from "./commands/UpdateSourceColumnMetadataCommand";
import { type UpdateSourceMetadataCommandInput, type UpdateSourceMetadataCommandOutput } from "./commands/UpdateSourceMetadataCommand";
import { type UpdateSourceTableKeysCommandInput, type UpdateSourceTableKeysCommandOutput } from "./commands/UpdateSourceTableKeysCommand";
import { type UpdateSourceTableMetadataCommandInput, type UpdateSourceTableMetadataCommandOutput } from "./commands/UpdateSourceTableMetadataCommand";
import { type ValidateProposalCommandInput, type ValidateProposalCommandOutput } from "./commands/ValidateProposalCommand";
import { ControlPlaneServiceClient } from "./ControlPlaneServiceClient";
export interface ControlPlaneService {
    /**
     * @see {@link GetSystemHealthCommand}
     */
    getSystemHealth(): Promise<GetSystemHealthCommandOutput>;
    getSystemHealth(args: GetSystemHealthCommandInput, options?: __HttpHandlerOptions): Promise<GetSystemHealthCommandOutput>;
    getSystemHealth(args: GetSystemHealthCommandInput, cb: (err: any, data?: GetSystemHealthCommandOutput) => void): void;
    getSystemHealth(args: GetSystemHealthCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: GetSystemHealthCommandOutput) => void): void;
    /**
     * @see {@link HealthCheckCommand}
     */
    healthCheck(): Promise<HealthCheckCommandOutput>;
    healthCheck(args: HealthCheckCommandInput, options?: __HttpHandlerOptions): Promise<HealthCheckCommandOutput>;
    healthCheck(args: HealthCheckCommandInput, cb: (err: any, data?: HealthCheckCommandOutput) => void): void;
    healthCheck(args: HealthCheckCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: HealthCheckCommandOutput) => void): void;
    /**
     * @see {@link CreateGrantCommand}
     */
    createGrant(args: CreateGrantCommandInput, options?: __HttpHandlerOptions): Promise<CreateGrantCommandOutput>;
    createGrant(args: CreateGrantCommandInput, cb: (err: any, data?: CreateGrantCommandOutput) => void): void;
    createGrant(args: CreateGrantCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: CreateGrantCommandOutput) => void): void;
    /**
     * @see {@link CreatePlatformGrantCommand}
     */
    createPlatformGrant(args: CreatePlatformGrantCommandInput, options?: __HttpHandlerOptions): Promise<CreatePlatformGrantCommandOutput>;
    createPlatformGrant(args: CreatePlatformGrantCommandInput, cb: (err: any, data?: CreatePlatformGrantCommandOutput) => void): void;
    createPlatformGrant(args: CreatePlatformGrantCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: CreatePlatformGrantCommandOutput) => void): void;
    /**
     * @see {@link DeleteGrantCommand}
     */
    deleteGrant(args: DeleteGrantCommandInput, options?: __HttpHandlerOptions): Promise<DeleteGrantCommandOutput>;
    deleteGrant(args: DeleteGrantCommandInput, cb: (err: any, data?: DeleteGrantCommandOutput) => void): void;
    deleteGrant(args: DeleteGrantCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: DeleteGrantCommandOutput) => void): void;
    /**
     * @see {@link DeletePlatformGrantCommand}
     */
    deletePlatformGrant(args: DeletePlatformGrantCommandInput, options?: __HttpHandlerOptions): Promise<DeletePlatformGrantCommandOutput>;
    deletePlatformGrant(args: DeletePlatformGrantCommandInput, cb: (err: any, data?: DeletePlatformGrantCommandOutput) => void): void;
    deletePlatformGrant(args: DeletePlatformGrantCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: DeletePlatformGrantCommandOutput) => void): void;
    /**
     * @see {@link ListNamespaceGrantsCommand}
     */
    listNamespaceGrants(args: ListNamespaceGrantsCommandInput, options?: __HttpHandlerOptions): Promise<ListNamespaceGrantsCommandOutput>;
    listNamespaceGrants(args: ListNamespaceGrantsCommandInput, cb: (err: any, data?: ListNamespaceGrantsCommandOutput) => void): void;
    listNamespaceGrants(args: ListNamespaceGrantsCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: ListNamespaceGrantsCommandOutput) => void): void;
    /**
     * @see {@link ListPlatformGrantsCommand}
     */
    listPlatformGrants(): Promise<ListPlatformGrantsCommandOutput>;
    listPlatformGrants(args: ListPlatformGrantsCommandInput, options?: __HttpHandlerOptions): Promise<ListPlatformGrantsCommandOutput>;
    listPlatformGrants(args: ListPlatformGrantsCommandInput, cb: (err: any, data?: ListPlatformGrantsCommandOutput) => void): void;
    listPlatformGrants(args: ListPlatformGrantsCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: ListPlatformGrantsCommandOutput) => void): void;
    /**
     * @see {@link ListPrincipalGrantsCommand}
     */
    listPrincipalGrants(args: ListPrincipalGrantsCommandInput, options?: __HttpHandlerOptions): Promise<ListPrincipalGrantsCommandOutput>;
    listPrincipalGrants(args: ListPrincipalGrantsCommandInput, cb: (err: any, data?: ListPrincipalGrantsCommandOutput) => void): void;
    listPrincipalGrants(args: ListPrincipalGrantsCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: ListPrincipalGrantsCommandOutput) => void): void;
    /**
     * @see {@link BulkDeleteMetricsCommand}
     */
    bulkDeleteMetrics(args: BulkDeleteMetricsCommandInput, options?: __HttpHandlerOptions): Promise<BulkDeleteMetricsCommandOutput>;
    bulkDeleteMetrics(args: BulkDeleteMetricsCommandInput, cb: (err: any, data?: BulkDeleteMetricsCommandOutput) => void): void;
    bulkDeleteMetrics(args: BulkDeleteMetricsCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: BulkDeleteMetricsCommandOutput) => void): void;
    /**
     * @see {@link CreateMetricCommand}
     */
    createMetric(args: CreateMetricCommandInput, options?: __HttpHandlerOptions): Promise<CreateMetricCommandOutput>;
    createMetric(args: CreateMetricCommandInput, cb: (err: any, data?: CreateMetricCommandOutput) => void): void;
    createMetric(args: CreateMetricCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: CreateMetricCommandOutput) => void): void;
    /**
     * @see {@link DeleteMetricCommand}
     */
    deleteMetric(args: DeleteMetricCommandInput, options?: __HttpHandlerOptions): Promise<DeleteMetricCommandOutput>;
    deleteMetric(args: DeleteMetricCommandInput, cb: (err: any, data?: DeleteMetricCommandOutput) => void): void;
    deleteMetric(args: DeleteMetricCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: DeleteMetricCommandOutput) => void): void;
    /**
     * @see {@link ExportOsiCommand}
     */
    exportOsi(args: ExportOsiCommandInput, options?: __HttpHandlerOptions): Promise<ExportOsiCommandOutput>;
    exportOsi(args: ExportOsiCommandInput, cb: (err: any, data?: ExportOsiCommandOutput) => void): void;
    exportOsi(args: ExportOsiCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: ExportOsiCommandOutput) => void): void;
    /**
     * @see {@link GetImportJobCommand}
     */
    getImportJob(args: GetImportJobCommandInput, options?: __HttpHandlerOptions): Promise<GetImportJobCommandOutput>;
    getImportJob(args: GetImportJobCommandInput, cb: (err: any, data?: GetImportJobCommandOutput) => void): void;
    getImportJob(args: GetImportJobCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: GetImportJobCommandOutput) => void): void;
    /**
     * @see {@link GetMetricCommand}
     */
    getMetric(args: GetMetricCommandInput, options?: __HttpHandlerOptions): Promise<GetMetricCommandOutput>;
    getMetric(args: GetMetricCommandInput, cb: (err: any, data?: GetMetricCommandOutput) => void): void;
    getMetric(args: GetMetricCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: GetMetricCommandOutput) => void): void;
    /**
     * @see {@link GetOsiUploadUrlCommand}
     */
    getOsiUploadUrl(args: GetOsiUploadUrlCommandInput, options?: __HttpHandlerOptions): Promise<GetOsiUploadUrlCommandOutput>;
    getOsiUploadUrl(args: GetOsiUploadUrlCommandInput, cb: (err: any, data?: GetOsiUploadUrlCommandOutput) => void): void;
    getOsiUploadUrl(args: GetOsiUploadUrlCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: GetOsiUploadUrlCommandOutput) => void): void;
    /**
     * @see {@link ImportOsiCommand}
     */
    importOsi(args: ImportOsiCommandInput, options?: __HttpHandlerOptions): Promise<ImportOsiCommandOutput>;
    importOsi(args: ImportOsiCommandInput, cb: (err: any, data?: ImportOsiCommandOutput) => void): void;
    importOsi(args: ImportOsiCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: ImportOsiCommandOutput) => void): void;
    /**
     * @see {@link ListMetricsCommand}
     */
    listMetrics(args: ListMetricsCommandInput, options?: __HttpHandlerOptions): Promise<ListMetricsCommandOutput>;
    listMetrics(args: ListMetricsCommandInput, cb: (err: any, data?: ListMetricsCommandOutput) => void): void;
    listMetrics(args: ListMetricsCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: ListMetricsCommandOutput) => void): void;
    /**
     * @see {@link UpdateMetricCommand}
     */
    updateMetric(args: UpdateMetricCommandInput, options?: __HttpHandlerOptions): Promise<UpdateMetricCommandOutput>;
    updateMetric(args: UpdateMetricCommandInput, cb: (err: any, data?: UpdateMetricCommandOutput) => void): void;
    updateMetric(args: UpdateMetricCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: UpdateMetricCommandOutput) => void): void;
    /**
     * @see {@link CloseNamespaceToAgentsCommand}
     */
    closeNamespaceToAgents(args: CloseNamespaceToAgentsCommandInput, options?: __HttpHandlerOptions): Promise<CloseNamespaceToAgentsCommandOutput>;
    closeNamespaceToAgents(args: CloseNamespaceToAgentsCommandInput, cb: (err: any, data?: CloseNamespaceToAgentsCommandOutput) => void): void;
    closeNamespaceToAgents(args: CloseNamespaceToAgentsCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: CloseNamespaceToAgentsCommandOutput) => void): void;
    /**
     * @see {@link CreateNamespaceCommand}
     */
    createNamespace(args: CreateNamespaceCommandInput, options?: __HttpHandlerOptions): Promise<CreateNamespaceCommandOutput>;
    createNamespace(args: CreateNamespaceCommandInput, cb: (err: any, data?: CreateNamespaceCommandOutput) => void): void;
    createNamespace(args: CreateNamespaceCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: CreateNamespaceCommandOutput) => void): void;
    /**
     * @see {@link DeleteNamespaceCommand}
     */
    deleteNamespace(args: DeleteNamespaceCommandInput, options?: __HttpHandlerOptions): Promise<DeleteNamespaceCommandOutput>;
    deleteNamespace(args: DeleteNamespaceCommandInput, cb: (err: any, data?: DeleteNamespaceCommandOutput) => void): void;
    deleteNamespace(args: DeleteNamespaceCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: DeleteNamespaceCommandOutput) => void): void;
    /**
     * @see {@link GetNamespaceCommand}
     */
    getNamespace(args: GetNamespaceCommandInput, options?: __HttpHandlerOptions): Promise<GetNamespaceCommandOutput>;
    getNamespace(args: GetNamespaceCommandInput, cb: (err: any, data?: GetNamespaceCommandOutput) => void): void;
    getNamespace(args: GetNamespaceCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: GetNamespaceCommandOutput) => void): void;
    /**
     * @see {@link GetNamespaceAgentAccessCommand}
     */
    getNamespaceAgentAccess(args: GetNamespaceAgentAccessCommandInput, options?: __HttpHandlerOptions): Promise<GetNamespaceAgentAccessCommandOutput>;
    getNamespaceAgentAccess(args: GetNamespaceAgentAccessCommandInput, cb: (err: any, data?: GetNamespaceAgentAccessCommandOutput) => void): void;
    getNamespaceAgentAccess(args: GetNamespaceAgentAccessCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: GetNamespaceAgentAccessCommandOutput) => void): void;
    /**
     * @see {@link ListNamespacesCommand}
     */
    listNamespaces(): Promise<ListNamespacesCommandOutput>;
    listNamespaces(args: ListNamespacesCommandInput, options?: __HttpHandlerOptions): Promise<ListNamespacesCommandOutput>;
    listNamespaces(args: ListNamespacesCommandInput, cb: (err: any, data?: ListNamespacesCommandOutput) => void): void;
    listNamespaces(args: ListNamespacesCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: ListNamespacesCommandOutput) => void): void;
    /**
     * @see {@link OpenNamespaceToAgentsCommand}
     */
    openNamespaceToAgents(args: OpenNamespaceToAgentsCommandInput, options?: __HttpHandlerOptions): Promise<OpenNamespaceToAgentsCommandOutput>;
    openNamespaceToAgents(args: OpenNamespaceToAgentsCommandInput, cb: (err: any, data?: OpenNamespaceToAgentsCommandOutput) => void): void;
    openNamespaceToAgents(args: OpenNamespaceToAgentsCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: OpenNamespaceToAgentsCommandOutput) => void): void;
    /**
     * @see {@link UpdateNamespaceCommand}
     */
    updateNamespace(args: UpdateNamespaceCommandInput, options?: __HttpHandlerOptions): Promise<UpdateNamespaceCommandOutput>;
    updateNamespace(args: UpdateNamespaceCommandInput, cb: (err: any, data?: UpdateNamespaceCommandOutput) => void): void;
    updateNamespace(args: UpdateNamespaceCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: UpdateNamespaceCommandOutput) => void): void;
    /**
     * @see {@link UpdateNamespaceStatusCommand}
     */
    updateNamespaceStatus(args: UpdateNamespaceStatusCommandInput, options?: __HttpHandlerOptions): Promise<UpdateNamespaceStatusCommandOutput>;
    updateNamespaceStatus(args: UpdateNamespaceStatusCommandInput, cb: (err: any, data?: UpdateNamespaceStatusCommandOutput) => void): void;
    updateNamespaceStatus(args: UpdateNamespaceStatusCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: UpdateNamespaceStatusCommandOutput) => void): void;
    /**
     * @see {@link DeleteOntologyCommand}
     */
    deleteOntology(args: DeleteOntologyCommandInput, options?: __HttpHandlerOptions): Promise<DeleteOntologyCommandOutput>;
    deleteOntology(args: DeleteOntologyCommandInput, cb: (err: any, data?: DeleteOntologyCommandOutput) => void): void;
    deleteOntology(args: DeleteOntologyCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: DeleteOntologyCommandOutput) => void): void;
    /**
     * @see {@link DownloadOntologyCommand}
     */
    downloadOntology(args: DownloadOntologyCommandInput, options?: __HttpHandlerOptions): Promise<DownloadOntologyCommandOutput>;
    downloadOntology(args: DownloadOntologyCommandInput, cb: (err: any, data?: DownloadOntologyCommandOutput) => void): void;
    downloadOntology(args: DownloadOntologyCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: DownloadOntologyCommandOutput) => void): void;
    /**
     * @see {@link GetGraphClassCommand}
     */
    getGraphClass(args: GetGraphClassCommandInput, options?: __HttpHandlerOptions): Promise<GetGraphClassCommandOutput>;
    getGraphClass(args: GetGraphClassCommandInput, cb: (err: any, data?: GetGraphClassCommandOutput) => void): void;
    getGraphClass(args: GetGraphClassCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: GetGraphClassCommandOutput) => void): void;
    /**
     * @see {@link GetGraphDatatypePropertyCommand}
     */
    getGraphDatatypeProperty(args: GetGraphDatatypePropertyCommandInput, options?: __HttpHandlerOptions): Promise<GetGraphDatatypePropertyCommandOutput>;
    getGraphDatatypeProperty(args: GetGraphDatatypePropertyCommandInput, cb: (err: any, data?: GetGraphDatatypePropertyCommandOutput) => void): void;
    getGraphDatatypeProperty(args: GetGraphDatatypePropertyCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: GetGraphDatatypePropertyCommandOutput) => void): void;
    /**
     * @see {@link GetGraphObjectPropertyCommand}
     */
    getGraphObjectProperty(args: GetGraphObjectPropertyCommandInput, options?: __HttpHandlerOptions): Promise<GetGraphObjectPropertyCommandOutput>;
    getGraphObjectProperty(args: GetGraphObjectPropertyCommandInput, cb: (err: any, data?: GetGraphObjectPropertyCommandOutput) => void): void;
    getGraphObjectProperty(args: GetGraphObjectPropertyCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: GetGraphObjectPropertyCommandOutput) => void): void;
    /**
     * @see {@link GetIngestStatusCommand}
     */
    getIngestStatus(args: GetIngestStatusCommandInput, options?: __HttpHandlerOptions): Promise<GetIngestStatusCommandOutput>;
    getIngestStatus(args: GetIngestStatusCommandInput, cb: (err: any, data?: GetIngestStatusCommandOutput) => void): void;
    getIngestStatus(args: GetIngestStatusCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: GetIngestStatusCommandOutput) => void): void;
    /**
     * @see {@link GetOntologyCommand}
     */
    getOntology(args: GetOntologyCommandInput, options?: __HttpHandlerOptions): Promise<GetOntologyCommandOutput>;
    getOntology(args: GetOntologyCommandInput, cb: (err: any, data?: GetOntologyCommandOutput) => void): void;
    getOntology(args: GetOntologyCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: GetOntologyCommandOutput) => void): void;
    /**
     * @see {@link GetOntologyOverviewCommand}
     */
    getOntologyOverview(args: GetOntologyOverviewCommandInput, options?: __HttpHandlerOptions): Promise<GetOntologyOverviewCommandOutput>;
    getOntologyOverview(args: GetOntologyOverviewCommandInput, cb: (err: any, data?: GetOntologyOverviewCommandOutput) => void): void;
    getOntologyOverview(args: GetOntologyOverviewCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: GetOntologyOverviewCommandOutput) => void): void;
    /**
     * @see {@link GetOntologyUploadUrlCommand}
     */
    getOntologyUploadUrl(args: GetOntologyUploadUrlCommandInput, options?: __HttpHandlerOptions): Promise<GetOntologyUploadUrlCommandOutput>;
    getOntologyUploadUrl(args: GetOntologyUploadUrlCommandInput, cb: (err: any, data?: GetOntologyUploadUrlCommandOutput) => void): void;
    getOntologyUploadUrl(args: GetOntologyUploadUrlCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: GetOntologyUploadUrlCommandOutput) => void): void;
    /**
     * @see {@link GraphSearchCommand}
     */
    graphSearch(args: GraphSearchCommandInput, options?: __HttpHandlerOptions): Promise<GraphSearchCommandOutput>;
    graphSearch(args: GraphSearchCommandInput, cb: (err: any, data?: GraphSearchCommandOutput) => void): void;
    graphSearch(args: GraphSearchCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: GraphSearchCommandOutput) => void): void;
    /**
     * @see {@link IngestOntologyFromS3Command}
     */
    ingestOntologyFromS3(args: IngestOntologyFromS3CommandInput, options?: __HttpHandlerOptions): Promise<IngestOntologyFromS3CommandOutput>;
    ingestOntologyFromS3(args: IngestOntologyFromS3CommandInput, cb: (err: any, data?: IngestOntologyFromS3CommandOutput) => void): void;
    ingestOntologyFromS3(args: IngestOntologyFromS3CommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: IngestOntologyFromS3CommandOutput) => void): void;
    /**
     * @see {@link ListOntologiesCommand}
     */
    listOntologies(args: ListOntologiesCommandInput, options?: __HttpHandlerOptions): Promise<ListOntologiesCommandOutput>;
    listOntologies(args: ListOntologiesCommandInput, cb: (err: any, data?: ListOntologiesCommandOutput) => void): void;
    listOntologies(args: ListOntologiesCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: ListOntologiesCommandOutput) => void): void;
    /**
     * @see {@link AcceptProposalCommand}
     */
    acceptProposal(args: AcceptProposalCommandInput, options?: __HttpHandlerOptions): Promise<AcceptProposalCommandOutput>;
    acceptProposal(args: AcceptProposalCommandInput, cb: (err: any, data?: AcceptProposalCommandOutput) => void): void;
    acceptProposal(args: AcceptProposalCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: AcceptProposalCommandOutput) => void): void;
    /**
     * @see {@link CancelProposalCommand}
     */
    cancelProposal(args: CancelProposalCommandInput, options?: __HttpHandlerOptions): Promise<CancelProposalCommandOutput>;
    cancelProposal(args: CancelProposalCommandInput, cb: (err: any, data?: CancelProposalCommandOutput) => void): void;
    cancelProposal(args: CancelProposalCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: CancelProposalCommandOutput) => void): void;
    /**
     * @see {@link CompileConstraintsCommand}
     */
    compileConstraints(args: CompileConstraintsCommandInput, options?: __HttpHandlerOptions): Promise<CompileConstraintsCommandOutput>;
    compileConstraints(args: CompileConstraintsCommandInput, cb: (err: any, data?: CompileConstraintsCommandOutput) => void): void;
    compileConstraints(args: CompileConstraintsCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: CompileConstraintsCommandOutput) => void): void;
    /**
     * @see {@link GetInductionJobCommand}
     */
    getInductionJob(args: GetInductionJobCommandInput, options?: __HttpHandlerOptions): Promise<GetInductionJobCommandOutput>;
    getInductionJob(args: GetInductionJobCommandInput, cb: (err: any, data?: GetInductionJobCommandOutput) => void): void;
    getInductionJob(args: GetInductionJobCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: GetInductionJobCommandOutput) => void): void;
    /**
     * @see {@link GetInferConstraintsJobCommand}
     */
    getInferConstraintsJob(args: GetInferConstraintsJobCommandInput, options?: __HttpHandlerOptions): Promise<GetInferConstraintsJobCommandOutput>;
    getInferConstraintsJob(args: GetInferConstraintsJobCommandInput, cb: (err: any, data?: GetInferConstraintsJobCommandOutput) => void): void;
    getInferConstraintsJob(args: GetInferConstraintsJobCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: GetInferConstraintsJobCommandOutput) => void): void;
    /**
     * @see {@link GetProposalCommand}
     */
    getProposal(args: GetProposalCommandInput, options?: __HttpHandlerOptions): Promise<GetProposalCommandOutput>;
    getProposal(args: GetProposalCommandInput, cb: (err: any, data?: GetProposalCommandOutput) => void): void;
    getProposal(args: GetProposalCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: GetProposalCommandOutput) => void): void;
    /**
     * @see {@link GetProposalUploadUrlsCommand}
     */
    getProposalUploadUrls(args: GetProposalUploadUrlsCommandInput, options?: __HttpHandlerOptions): Promise<GetProposalUploadUrlsCommandOutput>;
    getProposalUploadUrls(args: GetProposalUploadUrlsCommandInput, cb: (err: any, data?: GetProposalUploadUrlsCommandOutput) => void): void;
    getProposalUploadUrls(args: GetProposalUploadUrlsCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: GetProposalUploadUrlsCommandOutput) => void): void;
    /**
     * @see {@link GetProposalValidationJobCommand}
     */
    getProposalValidationJob(args: GetProposalValidationJobCommandInput, options?: __HttpHandlerOptions): Promise<GetProposalValidationJobCommandOutput>;
    getProposalValidationJob(args: GetProposalValidationJobCommandInput, cb: (err: any, data?: GetProposalValidationJobCommandOutput) => void): void;
    getProposalValidationJob(args: GetProposalValidationJobCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: GetProposalValidationJobCommandOutput) => void): void;
    /**
     * @see {@link InferConstraintsCommand}
     */
    inferConstraints(args: InferConstraintsCommandInput, options?: __HttpHandlerOptions): Promise<InferConstraintsCommandOutput>;
    inferConstraints(args: InferConstraintsCommandInput, cb: (err: any, data?: InferConstraintsCommandOutput) => void): void;
    inferConstraints(args: InferConstraintsCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: InferConstraintsCommandOutput) => void): void;
    /**
     * @see {@link ListFoundationalOntologiesCommand}
     */
    listFoundationalOntologies(args: ListFoundationalOntologiesCommandInput, options?: __HttpHandlerOptions): Promise<ListFoundationalOntologiesCommandOutput>;
    listFoundationalOntologies(args: ListFoundationalOntologiesCommandInput, cb: (err: any, data?: ListFoundationalOntologiesCommandOutput) => void): void;
    listFoundationalOntologies(args: ListFoundationalOntologiesCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: ListFoundationalOntologiesCommandOutput) => void): void;
    /**
     * @see {@link ListInducedDatasourcesCommand}
     */
    listInducedDatasources(args: ListInducedDatasourcesCommandInput, options?: __HttpHandlerOptions): Promise<ListInducedDatasourcesCommandOutput>;
    listInducedDatasources(args: ListInducedDatasourcesCommandInput, cb: (err: any, data?: ListInducedDatasourcesCommandOutput) => void): void;
    listInducedDatasources(args: ListInducedDatasourcesCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: ListInducedDatasourcesCommandOutput) => void): void;
    /**
     * @see {@link ListProposalsCommand}
     */
    listProposals(args: ListProposalsCommandInput, options?: __HttpHandlerOptions): Promise<ListProposalsCommandOutput>;
    listProposals(args: ListProposalsCommandInput, cb: (err: any, data?: ListProposalsCommandOutput) => void): void;
    listProposals(args: ListProposalsCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: ListProposalsCommandOutput) => void): void;
    /**
     * @see {@link LoadFoundationalOntologyCommand}
     */
    loadFoundationalOntology(args: LoadFoundationalOntologyCommandInput, options?: __HttpHandlerOptions): Promise<LoadFoundationalOntologyCommandOutput>;
    loadFoundationalOntology(args: LoadFoundationalOntologyCommandInput, cb: (err: any, data?: LoadFoundationalOntologyCommandOutput) => void): void;
    loadFoundationalOntology(args: LoadFoundationalOntologyCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: LoadFoundationalOntologyCommandOutput) => void): void;
    /**
     * @see {@link RejectProposalsCommand}
     */
    rejectProposals(args: RejectProposalsCommandInput, options?: __HttpHandlerOptions): Promise<RejectProposalsCommandOutput>;
    rejectProposals(args: RejectProposalsCommandInput, cb: (err: any, data?: RejectProposalsCommandOutput) => void): void;
    rejectProposals(args: RejectProposalsCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: RejectProposalsCommandOutput) => void): void;
    /**
     * @see {@link RepairProposalDatatypesCommand}
     */
    repairProposalDatatypes(args: RepairProposalDatatypesCommandInput, options?: __HttpHandlerOptions): Promise<RepairProposalDatatypesCommandOutput>;
    repairProposalDatatypes(args: RepairProposalDatatypesCommandInput, cb: (err: any, data?: RepairProposalDatatypesCommandOutput) => void): void;
    repairProposalDatatypes(args: RepairProposalDatatypesCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: RepairProposalDatatypesCommandOutput) => void): void;
    /**
     * @see {@link StartInductionCommand}
     */
    startInduction(args: StartInductionCommandInput, options?: __HttpHandlerOptions): Promise<StartInductionCommandOutput>;
    startInduction(args: StartInductionCommandInput, cb: (err: any, data?: StartInductionCommandOutput) => void): void;
    startInduction(args: StartInductionCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: StartInductionCommandOutput) => void): void;
    /**
     * @see {@link UpdateProposalCommand}
     */
    updateProposal(args: UpdateProposalCommandInput, options?: __HttpHandlerOptions): Promise<UpdateProposalCommandOutput>;
    updateProposal(args: UpdateProposalCommandInput, cb: (err: any, data?: UpdateProposalCommandOutput) => void): void;
    updateProposal(args: UpdateProposalCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: UpdateProposalCommandOutput) => void): void;
    /**
     * @see {@link ValidateProposalCommand}
     */
    validateProposal(args: ValidateProposalCommandInput, options?: __HttpHandlerOptions): Promise<ValidateProposalCommandOutput>;
    validateProposal(args: ValidateProposalCommandInput, cb: (err: any, data?: ValidateProposalCommandOutput) => void): void;
    validateProposal(args: ValidateProposalCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: ValidateProposalCommandOutput) => void): void;
    /**
     * @see {@link GetNamespaceRoleCommand}
     */
    getNamespaceRole(args: GetNamespaceRoleCommandInput, options?: __HttpHandlerOptions): Promise<GetNamespaceRoleCommandOutput>;
    getNamespaceRole(args: GetNamespaceRoleCommandInput, cb: (err: any, data?: GetNamespaceRoleCommandOutput) => void): void;
    getNamespaceRole(args: GetNamespaceRoleCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: GetNamespaceRoleCommandOutput) => void): void;
    /**
     * @see {@link ListNamespaceRolesCommand}
     */
    listNamespaceRoles(args: ListNamespaceRolesCommandInput, options?: __HttpHandlerOptions): Promise<ListNamespaceRolesCommandOutput>;
    listNamespaceRoles(args: ListNamespaceRolesCommandInput, cb: (err: any, data?: ListNamespaceRolesCommandOutput) => void): void;
    listNamespaceRoles(args: ListNamespaceRolesCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: ListNamespaceRolesCommandOutput) => void): void;
    /**
     * @see {@link ListPlatformRolesCommand}
     */
    listPlatformRoles(): Promise<ListPlatformRolesCommandOutput>;
    listPlatformRoles(args: ListPlatformRolesCommandInput, options?: __HttpHandlerOptions): Promise<ListPlatformRolesCommandOutput>;
    listPlatformRoles(args: ListPlatformRolesCommandInput, cb: (err: any, data?: ListPlatformRolesCommandOutput) => void): void;
    listPlatformRoles(args: ListPlatformRolesCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: ListPlatformRolesCommandOutput) => void): void;
    /**
     * @see {@link ApproveSourceCommand}
     */
    approveSource(args: ApproveSourceCommandInput, options?: __HttpHandlerOptions): Promise<ApproveSourceCommandOutput>;
    approveSource(args: ApproveSourceCommandInput, cb: (err: any, data?: ApproveSourceCommandOutput) => void): void;
    approveSource(args: ApproveSourceCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: ApproveSourceCommandOutput) => void): void;
    /**
     * @see {@link CreateSourceCommand}
     */
    createSource(args: CreateSourceCommandInput, options?: __HttpHandlerOptions): Promise<CreateSourceCommandOutput>;
    createSource(args: CreateSourceCommandInput, cb: (err: any, data?: CreateSourceCommandOutput) => void): void;
    createSource(args: CreateSourceCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: CreateSourceCommandOutput) => void): void;
    /**
     * @see {@link DeleteSourceCommand}
     */
    deleteSource(args: DeleteSourceCommandInput, options?: __HttpHandlerOptions): Promise<DeleteSourceCommandOutput>;
    deleteSource(args: DeleteSourceCommandInput, cb: (err: any, data?: DeleteSourceCommandOutput) => void): void;
    deleteSource(args: DeleteSourceCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: DeleteSourceCommandOutput) => void): void;
    /**
     * @see {@link GetSourceCommand}
     */
    getSource(args: GetSourceCommandInput, options?: __HttpHandlerOptions): Promise<GetSourceCommandOutput>;
    getSource(args: GetSourceCommandInput, cb: (err: any, data?: GetSourceCommandOutput) => void): void;
    getSource(args: GetSourceCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: GetSourceCommandOutput) => void): void;
    /**
     * @see {@link GetSourceScanJobCommand}
     */
    getSourceScanJob(args: GetSourceScanJobCommandInput, options?: __HttpHandlerOptions): Promise<GetSourceScanJobCommandOutput>;
    getSourceScanJob(args: GetSourceScanJobCommandInput, cb: (err: any, data?: GetSourceScanJobCommandOutput) => void): void;
    getSourceScanJob(args: GetSourceScanJobCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: GetSourceScanJobCommandOutput) => void): void;
    /**
     * @see {@link GetSourceTableCommand}
     */
    getSourceTable(args: GetSourceTableCommandInput, options?: __HttpHandlerOptions): Promise<GetSourceTableCommandOutput>;
    getSourceTable(args: GetSourceTableCommandInput, cb: (err: any, data?: GetSourceTableCommandOutput) => void): void;
    getSourceTable(args: GetSourceTableCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: GetSourceTableCommandOutput) => void): void;
    /**
     * @see {@link GetSourceUploadUrlsCommand}
     */
    getSourceUploadUrls(args: GetSourceUploadUrlsCommandInput, options?: __HttpHandlerOptions): Promise<GetSourceUploadUrlsCommandOutput>;
    getSourceUploadUrls(args: GetSourceUploadUrlsCommandInput, cb: (err: any, data?: GetSourceUploadUrlsCommandOutput) => void): void;
    getSourceUploadUrls(args: GetSourceUploadUrlsCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: GetSourceUploadUrlsCommandOutput) => void): void;
    /**
     * @see {@link KeepRescanRemovalCommand}
     */
    keepRescanRemoval(args: KeepRescanRemovalCommandInput, options?: __HttpHandlerOptions): Promise<KeepRescanRemovalCommandOutput>;
    keepRescanRemoval(args: KeepRescanRemovalCommandInput, cb: (err: any, data?: KeepRescanRemovalCommandOutput) => void): void;
    keepRescanRemoval(args: KeepRescanRemovalCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: KeepRescanRemovalCommandOutput) => void): void;
    /**
     * @see {@link ListSourcesCommand}
     */
    listSources(args: ListSourcesCommandInput, options?: __HttpHandlerOptions): Promise<ListSourcesCommandOutput>;
    listSources(args: ListSourcesCommandInput, cb: (err: any, data?: ListSourcesCommandOutput) => void): void;
    listSources(args: ListSourcesCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: ListSourcesCommandOutput) => void): void;
    /**
     * @see {@link ListSourceScanJobsCommand}
     */
    listSourceScanJobs(args: ListSourceScanJobsCommandInput, options?: __HttpHandlerOptions): Promise<ListSourceScanJobsCommandOutput>;
    listSourceScanJobs(args: ListSourceScanJobsCommandInput, cb: (err: any, data?: ListSourceScanJobsCommandOutput) => void): void;
    listSourceScanJobs(args: ListSourceScanJobsCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: ListSourceScanJobsCommandOutput) => void): void;
    /**
     * @see {@link ListSourceTablesCommand}
     */
    listSourceTables(args: ListSourceTablesCommandInput, options?: __HttpHandlerOptions): Promise<ListSourceTablesCommandOutput>;
    listSourceTables(args: ListSourceTablesCommandInput, cb: (err: any, data?: ListSourceTablesCommandOutput) => void): void;
    listSourceTables(args: ListSourceTablesCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: ListSourceTablesCommandOutput) => void): void;
    /**
     * @see {@link PutSourceEventRescanCommand}
     */
    putSourceEventRescan(args: PutSourceEventRescanCommandInput, options?: __HttpHandlerOptions): Promise<PutSourceEventRescanCommandOutput>;
    putSourceEventRescan(args: PutSourceEventRescanCommandInput, cb: (err: any, data?: PutSourceEventRescanCommandOutput) => void): void;
    putSourceEventRescan(args: PutSourceEventRescanCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: PutSourceEventRescanCommandOutput) => void): void;
    /**
     * @see {@link PutSourceRescanScheduleCommand}
     */
    putSourceRescanSchedule(args: PutSourceRescanScheduleCommandInput, options?: __HttpHandlerOptions): Promise<PutSourceRescanScheduleCommandOutput>;
    putSourceRescanSchedule(args: PutSourceRescanScheduleCommandInput, cb: (err: any, data?: PutSourceRescanScheduleCommandOutput) => void): void;
    putSourceRescanSchedule(args: PutSourceRescanScheduleCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: PutSourceRescanScheduleCommandOutput) => void): void;
    /**
     * @see {@link RejectSourceCommand}
     */
    rejectSource(args: RejectSourceCommandInput, options?: __HttpHandlerOptions): Promise<RejectSourceCommandOutput>;
    rejectSource(args: RejectSourceCommandInput, cb: (err: any, data?: RejectSourceCommandOutput) => void): void;
    rejectSource(args: RejectSourceCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: RejectSourceCommandOutput) => void): void;
    /**
     * @see {@link RescanSourceCommand}
     */
    rescanSource(args: RescanSourceCommandInput, options?: __HttpHandlerOptions): Promise<RescanSourceCommandOutput>;
    rescanSource(args: RescanSourceCommandInput, cb: (err: any, data?: RescanSourceCommandOutput) => void): void;
    rescanSource(args: RescanSourceCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: RescanSourceCommandOutput) => void): void;
    /**
     * @see {@link ReviewSourceColumnCommand}
     */
    reviewSourceColumn(args: ReviewSourceColumnCommandInput, options?: __HttpHandlerOptions): Promise<ReviewSourceColumnCommandOutput>;
    reviewSourceColumn(args: ReviewSourceColumnCommandInput, cb: (err: any, data?: ReviewSourceColumnCommandOutput) => void): void;
    reviewSourceColumn(args: ReviewSourceColumnCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: ReviewSourceColumnCommandOutput) => void): void;
    /**
     * @see {@link ReviewSourceTableCommand}
     */
    reviewSourceTable(args: ReviewSourceTableCommandInput, options?: __HttpHandlerOptions): Promise<ReviewSourceTableCommandOutput>;
    reviewSourceTable(args: ReviewSourceTableCommandInput, cb: (err: any, data?: ReviewSourceTableCommandOutput) => void): void;
    reviewSourceTable(args: ReviewSourceTableCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: ReviewSourceTableCommandOutput) => void): void;
    /**
     * @see {@link UpdateSourceColumnMetadataCommand}
     */
    updateSourceColumnMetadata(args: UpdateSourceColumnMetadataCommandInput, options?: __HttpHandlerOptions): Promise<UpdateSourceColumnMetadataCommandOutput>;
    updateSourceColumnMetadata(args: UpdateSourceColumnMetadataCommandInput, cb: (err: any, data?: UpdateSourceColumnMetadataCommandOutput) => void): void;
    updateSourceColumnMetadata(args: UpdateSourceColumnMetadataCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: UpdateSourceColumnMetadataCommandOutput) => void): void;
    /**
     * @see {@link UpdateSourceMetadataCommand}
     */
    updateSourceMetadata(args: UpdateSourceMetadataCommandInput, options?: __HttpHandlerOptions): Promise<UpdateSourceMetadataCommandOutput>;
    updateSourceMetadata(args: UpdateSourceMetadataCommandInput, cb: (err: any, data?: UpdateSourceMetadataCommandOutput) => void): void;
    updateSourceMetadata(args: UpdateSourceMetadataCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: UpdateSourceMetadataCommandOutput) => void): void;
    /**
     * @see {@link UpdateSourceTableKeysCommand}
     */
    updateSourceTableKeys(args: UpdateSourceTableKeysCommandInput, options?: __HttpHandlerOptions): Promise<UpdateSourceTableKeysCommandOutput>;
    updateSourceTableKeys(args: UpdateSourceTableKeysCommandInput, cb: (err: any, data?: UpdateSourceTableKeysCommandOutput) => void): void;
    updateSourceTableKeys(args: UpdateSourceTableKeysCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: UpdateSourceTableKeysCommandOutput) => void): void;
    /**
     * @see {@link UpdateSourceTableMetadataCommand}
     */
    updateSourceTableMetadata(args: UpdateSourceTableMetadataCommandInput, options?: __HttpHandlerOptions): Promise<UpdateSourceTableMetadataCommandOutput>;
    updateSourceTableMetadata(args: UpdateSourceTableMetadataCommandInput, cb: (err: any, data?: UpdateSourceTableMetadataCommandOutput) => void): void;
    updateSourceTableMetadata(args: UpdateSourceTableMetadataCommandInput, options: __HttpHandlerOptions, cb: (err: any, data?: UpdateSourceTableMetadataCommandOutput) => void): void;
    /**
     * @see {@link ListNamespaceGrantsCommand}
     * @param args - command input.
     * @param paginationConfig - optional pagination config.
     * @returns AsyncIterable of {@link ListNamespaceGrantsCommandOutput}.
     */
    paginateListNamespaceGrants(args: ListNamespaceGrantsCommandInput, paginationConfig?: Omit<PaginationConfiguration, "client">): Paginator<ListNamespaceGrantsCommandOutput>;
    /**
     * @see {@link ListPlatformGrantsCommand}
     * @param args - command input.
     * @param paginationConfig - optional pagination config.
     * @returns AsyncIterable of {@link ListPlatformGrantsCommandOutput}.
     */
    paginateListPlatformGrants(args?: ListPlatformGrantsCommandInput, paginationConfig?: Omit<PaginationConfiguration, "client">): Paginator<ListPlatformGrantsCommandOutput>;
    /**
     * @see {@link ListPrincipalGrantsCommand}
     * @param args - command input.
     * @param paginationConfig - optional pagination config.
     * @returns AsyncIterable of {@link ListPrincipalGrantsCommandOutput}.
     */
    paginateListPrincipalGrants(args: ListPrincipalGrantsCommandInput, paginationConfig?: Omit<PaginationConfiguration, "client">): Paginator<ListPrincipalGrantsCommandOutput>;
    /**
     * @see {@link ListMetricsCommand}
     * @param args - command input.
     * @param paginationConfig - optional pagination config.
     * @returns AsyncIterable of {@link ListMetricsCommandOutput}.
     */
    paginateListMetrics(args: ListMetricsCommandInput, paginationConfig?: Omit<PaginationConfiguration, "client">): Paginator<ListMetricsCommandOutput>;
    /**
     * @see {@link ListNamespacesCommand}
     * @param args - command input.
     * @param paginationConfig - optional pagination config.
     * @returns AsyncIterable of {@link ListNamespacesCommandOutput}.
     */
    paginateListNamespaces(args?: ListNamespacesCommandInput, paginationConfig?: Omit<PaginationConfiguration, "client">): Paginator<ListNamespacesCommandOutput>;
    /**
     * @see {@link ListOntologiesCommand}
     * @param args - command input.
     * @param paginationConfig - optional pagination config.
     * @returns AsyncIterable of {@link ListOntologiesCommandOutput}.
     */
    paginateListOntologies(args: ListOntologiesCommandInput, paginationConfig?: Omit<PaginationConfiguration, "client">): Paginator<ListOntologiesCommandOutput>;
    /**
     * @see {@link ListInducedDatasourcesCommand}
     * @param args - command input.
     * @param paginationConfig - optional pagination config.
     * @returns AsyncIterable of {@link ListInducedDatasourcesCommandOutput}.
     */
    paginateListInducedDatasources(args: ListInducedDatasourcesCommandInput, paginationConfig?: Omit<PaginationConfiguration, "client">): Paginator<ListInducedDatasourcesCommandOutput>;
    /**
     * @see {@link ListProposalsCommand}
     * @param args - command input.
     * @param paginationConfig - optional pagination config.
     * @returns AsyncIterable of {@link ListProposalsCommandOutput}.
     */
    paginateListProposals(args: ListProposalsCommandInput, paginationConfig?: Omit<PaginationConfiguration, "client">): Paginator<ListProposalsCommandOutput>;
    /**
     * @see {@link ListSourcesCommand}
     * @param args - command input.
     * @param paginationConfig - optional pagination config.
     * @returns AsyncIterable of {@link ListSourcesCommandOutput}.
     */
    paginateListSources(args: ListSourcesCommandInput, paginationConfig?: Omit<PaginationConfiguration, "client">): Paginator<ListSourcesCommandOutput>;
    /**
     * @see {@link ListSourceScanJobsCommand}
     * @param args - command input.
     * @param paginationConfig - optional pagination config.
     * @returns AsyncIterable of {@link ListSourceScanJobsCommandOutput}.
     */
    paginateListSourceScanJobs(args: ListSourceScanJobsCommandInput, paginationConfig?: Omit<PaginationConfiguration, "client">): Paginator<ListSourceScanJobsCommandOutput>;
    /**
     * @see {@link ListSourceTablesCommand}
     * @param args - command input.
     * @param paginationConfig - optional pagination config.
     * @returns AsyncIterable of {@link ListSourceTablesCommandOutput}.
     */
    paginateListSourceTables(args: ListSourceTablesCommandInput, paginationConfig?: Omit<PaginationConfiguration, "client">): Paginator<ListSourceTablesCommandOutput>;
}
/**
 * @public
 */
export declare class ControlPlaneService extends ControlPlaneServiceClient implements ControlPlaneService {
}
