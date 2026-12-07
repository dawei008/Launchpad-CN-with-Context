import { createAggregatedClient } from "@smithy/smithy-client";
import { AcceptProposalCommand, } from "./commands/AcceptProposalCommand";
import { ApproveSourceCommand, } from "./commands/ApproveSourceCommand";
import { BulkDeleteMetricsCommand, } from "./commands/BulkDeleteMetricsCommand";
import { CancelProposalCommand, } from "./commands/CancelProposalCommand";
import { CloseNamespaceToAgentsCommand, } from "./commands/CloseNamespaceToAgentsCommand";
import { CompileConstraintsCommand, } from "./commands/CompileConstraintsCommand";
import { CreateGrantCommand, } from "./commands/CreateGrantCommand";
import { CreateMetricCommand, } from "./commands/CreateMetricCommand";
import { CreateNamespaceCommand, } from "./commands/CreateNamespaceCommand";
import { CreatePlatformGrantCommand, } from "./commands/CreatePlatformGrantCommand";
import { CreateSourceCommand, } from "./commands/CreateSourceCommand";
import { DeleteGrantCommand, } from "./commands/DeleteGrantCommand";
import { DeleteMetricCommand, } from "./commands/DeleteMetricCommand";
import { DeleteNamespaceCommand, } from "./commands/DeleteNamespaceCommand";
import { DeleteOntologyCommand, } from "./commands/DeleteOntologyCommand";
import { DeletePlatformGrantCommand, } from "./commands/DeletePlatformGrantCommand";
import { DeleteSourceCommand, } from "./commands/DeleteSourceCommand";
import { DownloadOntologyCommand, } from "./commands/DownloadOntologyCommand";
import { ExportOsiCommand } from "./commands/ExportOsiCommand";
import { GetGraphClassCommand, } from "./commands/GetGraphClassCommand";
import { GetGraphDatatypePropertyCommand, } from "./commands/GetGraphDatatypePropertyCommand";
import { GetGraphObjectPropertyCommand, } from "./commands/GetGraphObjectPropertyCommand";
import { GetImportJobCommand, } from "./commands/GetImportJobCommand";
import { GetInductionJobCommand, } from "./commands/GetInductionJobCommand";
import { GetInferConstraintsJobCommand, } from "./commands/GetInferConstraintsJobCommand";
import { GetIngestStatusCommand, } from "./commands/GetIngestStatusCommand";
import { GetMetricCommand } from "./commands/GetMetricCommand";
import { GetNamespaceAgentAccessCommand, } from "./commands/GetNamespaceAgentAccessCommand";
import { GetNamespaceCommand, } from "./commands/GetNamespaceCommand";
import { GetNamespaceRoleCommand, } from "./commands/GetNamespaceRoleCommand";
import { GetOntologyCommand, } from "./commands/GetOntologyCommand";
import { GetOntologyOverviewCommand, } from "./commands/GetOntologyOverviewCommand";
import { GetOntologyUploadUrlCommand, } from "./commands/GetOntologyUploadUrlCommand";
import { GetOsiUploadUrlCommand, } from "./commands/GetOsiUploadUrlCommand";
import { GetProposalCommand, } from "./commands/GetProposalCommand";
import { GetProposalUploadUrlsCommand, } from "./commands/GetProposalUploadUrlsCommand";
import { GetProposalValidationJobCommand, } from "./commands/GetProposalValidationJobCommand";
import { GetSourceCommand } from "./commands/GetSourceCommand";
import { GetSourceScanJobCommand, } from "./commands/GetSourceScanJobCommand";
import { GetSourceTableCommand, } from "./commands/GetSourceTableCommand";
import { GetSourceUploadUrlsCommand, } from "./commands/GetSourceUploadUrlsCommand";
import { GetSystemHealthCommand, } from "./commands/GetSystemHealthCommand";
import { GraphSearchCommand, } from "./commands/GraphSearchCommand";
import { HealthCheckCommand, } from "./commands/HealthCheckCommand";
import { ImportOsiCommand } from "./commands/ImportOsiCommand";
import { InferConstraintsCommand, } from "./commands/InferConstraintsCommand";
import { IngestOntologyFromS3Command, } from "./commands/IngestOntologyFromS3Command";
import { KeepRescanRemovalCommand, } from "./commands/KeepRescanRemovalCommand";
import { ListFoundationalOntologiesCommand, } from "./commands/ListFoundationalOntologiesCommand";
import { ListInducedDatasourcesCommand, } from "./commands/ListInducedDatasourcesCommand";
import { ListMetricsCommand, } from "./commands/ListMetricsCommand";
import { ListNamespaceGrantsCommand, } from "./commands/ListNamespaceGrantsCommand";
import { ListNamespaceRolesCommand, } from "./commands/ListNamespaceRolesCommand";
import { ListNamespacesCommand, } from "./commands/ListNamespacesCommand";
import { ListOntologiesCommand, } from "./commands/ListOntologiesCommand";
import { ListPlatformGrantsCommand, } from "./commands/ListPlatformGrantsCommand";
import { ListPlatformRolesCommand, } from "./commands/ListPlatformRolesCommand";
import { ListPrincipalGrantsCommand, } from "./commands/ListPrincipalGrantsCommand";
import { ListProposalsCommand, } from "./commands/ListProposalsCommand";
import { ListSourceScanJobsCommand, } from "./commands/ListSourceScanJobsCommand";
import { ListSourcesCommand, } from "./commands/ListSourcesCommand";
import { ListSourceTablesCommand, } from "./commands/ListSourceTablesCommand";
import { LoadFoundationalOntologyCommand, } from "./commands/LoadFoundationalOntologyCommand";
import { OpenNamespaceToAgentsCommand, } from "./commands/OpenNamespaceToAgentsCommand";
import { PutSourceEventRescanCommand, } from "./commands/PutSourceEventRescanCommand";
import { PutSourceRescanScheduleCommand, } from "./commands/PutSourceRescanScheduleCommand";
import { RejectProposalsCommand, } from "./commands/RejectProposalsCommand";
import { RejectSourceCommand, } from "./commands/RejectSourceCommand";
import { RepairProposalDatatypesCommand, } from "./commands/RepairProposalDatatypesCommand";
import { RescanSourceCommand, } from "./commands/RescanSourceCommand";
import { ReviewSourceColumnCommand, } from "./commands/ReviewSourceColumnCommand";
import { ReviewSourceTableCommand, } from "./commands/ReviewSourceTableCommand";
import { StartInductionCommand, } from "./commands/StartInductionCommand";
import { UpdateMetricCommand, } from "./commands/UpdateMetricCommand";
import { UpdateNamespaceCommand, } from "./commands/UpdateNamespaceCommand";
import { UpdateNamespaceStatusCommand, } from "./commands/UpdateNamespaceStatusCommand";
import { UpdateProposalCommand, } from "./commands/UpdateProposalCommand";
import { UpdateSourceColumnMetadataCommand, } from "./commands/UpdateSourceColumnMetadataCommand";
import { UpdateSourceMetadataCommand, } from "./commands/UpdateSourceMetadataCommand";
import { UpdateSourceTableKeysCommand, } from "./commands/UpdateSourceTableKeysCommand";
import { UpdateSourceTableMetadataCommand, } from "./commands/UpdateSourceTableMetadataCommand";
import { ValidateProposalCommand, } from "./commands/ValidateProposalCommand";
import { ControlPlaneServiceClient } from "./ControlPlaneServiceClient";
import { paginateListInducedDatasources } from "./pagination/ListInducedDatasourcesPaginator";
import { paginateListMetrics } from "./pagination/ListMetricsPaginator";
import { paginateListNamespaceGrants } from "./pagination/ListNamespaceGrantsPaginator";
import { paginateListNamespaces } from "./pagination/ListNamespacesPaginator";
import { paginateListOntologies } from "./pagination/ListOntologiesPaginator";
import { paginateListPlatformGrants } from "./pagination/ListPlatformGrantsPaginator";
import { paginateListPrincipalGrants } from "./pagination/ListPrincipalGrantsPaginator";
import { paginateListProposals } from "./pagination/ListProposalsPaginator";
import { paginateListSourceScanJobs } from "./pagination/ListSourceScanJobsPaginator";
import { paginateListSources } from "./pagination/ListSourcesPaginator";
import { paginateListSourceTables } from "./pagination/ListSourceTablesPaginator";
const commands = {
    GetSystemHealthCommand,
    HealthCheckCommand,
    CreateGrantCommand,
    CreatePlatformGrantCommand,
    DeleteGrantCommand,
    DeletePlatformGrantCommand,
    ListNamespaceGrantsCommand,
    ListPlatformGrantsCommand,
    ListPrincipalGrantsCommand,
    BulkDeleteMetricsCommand,
    CreateMetricCommand,
    DeleteMetricCommand,
    ExportOsiCommand,
    GetImportJobCommand,
    GetMetricCommand,
    GetOsiUploadUrlCommand,
    ImportOsiCommand,
    ListMetricsCommand,
    UpdateMetricCommand,
    CloseNamespaceToAgentsCommand,
    CreateNamespaceCommand,
    DeleteNamespaceCommand,
    GetNamespaceCommand,
    GetNamespaceAgentAccessCommand,
    ListNamespacesCommand,
    OpenNamespaceToAgentsCommand,
    UpdateNamespaceCommand,
    UpdateNamespaceStatusCommand,
    DeleteOntologyCommand,
    DownloadOntologyCommand,
    GetGraphClassCommand,
    GetGraphDatatypePropertyCommand,
    GetGraphObjectPropertyCommand,
    GetIngestStatusCommand,
    GetOntologyCommand,
    GetOntologyOverviewCommand,
    GetOntologyUploadUrlCommand,
    GraphSearchCommand,
    IngestOntologyFromS3Command,
    ListOntologiesCommand,
    AcceptProposalCommand,
    CancelProposalCommand,
    CompileConstraintsCommand,
    GetInductionJobCommand,
    GetInferConstraintsJobCommand,
    GetProposalCommand,
    GetProposalUploadUrlsCommand,
    GetProposalValidationJobCommand,
    InferConstraintsCommand,
    ListFoundationalOntologiesCommand,
    ListInducedDatasourcesCommand,
    ListProposalsCommand,
    LoadFoundationalOntologyCommand,
    RejectProposalsCommand,
    RepairProposalDatatypesCommand,
    StartInductionCommand,
    UpdateProposalCommand,
    ValidateProposalCommand,
    GetNamespaceRoleCommand,
    ListNamespaceRolesCommand,
    ListPlatformRolesCommand,
    ApproveSourceCommand,
    CreateSourceCommand,
    DeleteSourceCommand,
    GetSourceCommand,
    GetSourceScanJobCommand,
    GetSourceTableCommand,
    GetSourceUploadUrlsCommand,
    KeepRescanRemovalCommand,
    ListSourcesCommand,
    ListSourceScanJobsCommand,
    ListSourceTablesCommand,
    PutSourceEventRescanCommand,
    PutSourceRescanScheduleCommand,
    RejectSourceCommand,
    RescanSourceCommand,
    ReviewSourceColumnCommand,
    ReviewSourceTableCommand,
    UpdateSourceColumnMetadataCommand,
    UpdateSourceMetadataCommand,
    UpdateSourceTableKeysCommand,
    UpdateSourceTableMetadataCommand,
};
const paginators = {
    paginateListNamespaceGrants,
    paginateListPlatformGrants,
    paginateListPrincipalGrants,
    paginateListMetrics,
    paginateListNamespaces,
    paginateListOntologies,
    paginateListInducedDatasources,
    paginateListProposals,
    paginateListSources,
    paginateListSourceScanJobs,
    paginateListSourceTables,
};
export class ControlPlaneService extends ControlPlaneServiceClient {
}
createAggregatedClient(commands, ControlPlaneService, { paginators });
